"""M4: the cache saves money, never crosses teams, and never serves a wrong answer."""
import time

import pytest

from tests.helpers import admin, chat, events_of, new_key, text_of, usage


def cache_status(key: str, text: str, **fields) -> str:
    reply = chat(key, text, **fields)
    assert reply.status_code == 200, reply.text
    time.sleep(0.15)  # saving happens just after the reply
    return reply.headers["X-Tomato-Cache"]


def test_repeat_is_free():
    key = new_key()
    first, second = chat(key, "What is a dosa?"), chat(key, "What is a dosa?")
    assert second.headers["X-Tomato-Cache"] == "hit" and text_of(first) == text_of(second)
    assert usage(key)["tokens"] == 18


@pytest.mark.parametrize("first, second", [
    ("What is the capital of France?", "Tell me the capital city of France"),
    ("How do I reset my password?", "What are the steps to reset my password?"),
    ("What is machine learning?", "Explain machine learning"),
    ("Why is the sky blue?", "What makes the sky look blue?")])
def test_same_meaning_hits(first, second):
    key = new_key()
    assert [cache_status(key, first), cache_status(key, second)] == ["miss", "semantic_hit"]


@pytest.mark.parametrize("first, second", [
    ("What is the capital of France?", "What is the capital of Germany?"),
    ("Is a refund allowed after 5 days?", "Is a refund allowed after 50 days?"),
    ("Can I eat this if I am allergic to nuts?", "Can I eat this if I am not allergic to nuts?"),
    ("Convert 10 USD to INR", "Convert 10 INR to USD"),
    ("Is the store open on Saturday?", "Is the store open on Sunday?"),
    ("How do I enable two factor login?", "How do I disable two factor login?"),
    ("Who won the 2018 world cup?", "Who won the 2022 world cup?")])
def test_look_alikes_miss(first, second):
    key = new_key()
    assert [cache_status(key, first), cache_status(key, second)] == ["miss", "miss"]


def test_answer_cut_off_by_the_token_limit():
    key, text = new_key(), "CUT_OFF Tell me about rice"
    assert [cache_status(key, text, max_tokens=5) for _ in range(2)] == ["miss", "hit"]
    assert cache_status(key, text, max_tokens=500) == "miss"  # a longer answer was asked for


def test_teams_never_share():
    assert [cache_status(new_key(), "What is an idli?") for _ in range(2)] == ["miss", "miss"]


def test_different_context_never_shares():
    key, question = new_key(), {"role": "user", "content": "Is it open?"}
    for system in ("You answer about the Pune branch", "You answer about the Delhi branch"):
        assert cache_status(key, "", messages=[{"role": "system", "content": system}, question]) == "miss"


@pytest.mark.parametrize("text", ["What is the weather today?", "My phone is 9876543210, what is a vada?"])
def test_never_cached(text):
    key = new_key()
    assert [cache_status(key, text) for _ in range(2)] == ["bypass", "bypass"]


def test_cached_reply_as_stream():
    key = new_key()
    original = text_of(chat(key, "What is a paratha?"))
    time.sleep(0.15)
    reply = chat(key, "What is a paratha?", stream=True)
    events = events_of(reply)
    assert reply.headers["X-Tomato-Cache"] == "hit" and events[-1] == "[DONE]"
    assert "".join(event["choices"][0]["delta"].get("content", "") for event in events[:-1]) == original


def test_ttl_and_threshold_are_settings():
    client = admin()
    team = client.post("/admin/api/teams", json={"name": f"ttl {time.time()}", "cache_ttl_seconds": 1}).json()
    assert cache_status(team["api_key"], "What is a samosa?") == "miss"
    time.sleep(1.2)
    assert cache_status(team["api_key"], "What is a samosa?") == "miss"  # expired
    strict = {"policy": "cheapest", "cache_threshold": 1.0}
    assert client.put(f"/admin/api/teams/{team['id']}", json=strict).status_code == 200
    time.sleep(2.2)  # the longest time a gateway keeps old settings
    assert cache_status(team["api_key"], "What is machine learning?") == "miss"
    assert cache_status(team["api_key"], "Explain machine learning") == "miss"  # similar, but not 1.0
