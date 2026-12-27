"""M2 with real provider errors instead of the chaos header. Runs alone, because it affects the shared breaker."""
import json
import time

import pytest

from tests.helpers import admin, chat, events_of, new_key, trace_of


@pytest.mark.parametrize("problem, tries", [("DOWN:mock-a", 2), ("BUSY:mock-a", 1), ("EMPTY", 2)])
def test_errors_fall_back(problem, tries):
    """A 500 is retried once. A 429 asking for 30 seconds is not, because another provider is quicker."""
    reply = chat(new_key(), f"{problem} please", model="mock-small")
    assert reply.status_code == 200 and reply.headers["X-Tomato-Provider"] != "mock-a"
    attempts = trace_of(admin(), reply)["attempts"]
    assert [a["provider"] for a in attempts].count("mock-a") == tries
    for _ in range(4):  # successes keep the shared breaker closed
        chat(new_key(), model="mock-small")


def test_stream_that_breaks_halfway():
    events = events_of(chat(new_key(), "CUT_STREAM now", stream=True))
    assert events[-1]["error"]["code"] == "stream_interrupted" and events[0]["choices"]


def test_live_breaker_opens_then_closes():
    client, key = admin(), new_key()
    for number in range(12):
        assert chat(key, f"DOWN:mock-b {number}", model="mock-medium").status_code == 200
    state = {p["name"]: p["breaker"] for p in client.get("/admin/api/providers").json()["providers"]}
    assert state["mock-b"] == "open", json.dumps(state)
    assert chat(key, model="mock-medium").headers["X-Tomato-Provider"] != "mock-b"  # skipped while open
    time.sleep(21)
    assert chat(key, "Recovered", model="mock-medium").headers["X-Tomato-Provider"] == "mock-b"  # the test call worked
    state = {p["name"]: p["breaker"] for p in client.get("/admin/api/providers").json()["providers"]}
    assert state["mock-b"] == "closed"


def test_streams_that_keep_breaking_open_the_breaker():
    client, key = admin(), new_key()
    for number in range(8):
        chat(key, f"CUT_STREAM {number}", model="mock-large", stream=True)
    state = {p["name"]: p["breaker"] for p in client.get("/admin/api/providers").json()["providers"]}
    assert state["mock-c"] == "open"


def test_empty_answers_do_not_open_the_breaker():
    client, key = admin(), new_key()
    for number in range(8):
        assert chat(key, f"EMPTY {number}", model="mock-small").headers["X-Tomato-Provider"] != "mock-a"
    state = {p["name"]: p["breaker"] for p in client.get("/admin/api/providers").json()["providers"]}
    assert state["mock-a"] == "closed"
