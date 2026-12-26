"""M2: policies, fallback and the circuit breaker, using the judges' chaos header."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.helpers import admin, chat, events_of, http, new_key, text_of, trace_of

PROVIDERS = ["mock-a", "mock-b", "mock-c"]


def fail(*names: str) -> dict:
    return {"X-Tomato-Chaos": f"fail-provider={','.join(names)}"}


def test_provider_list():
    assert http.get("/api/eval/providers").json() == {"providers": PROVIDERS}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", PROVIDERS)
def test_any_provider_may_fail(name, stream):
    reply = chat(new_key(), headers=fail(name), stream=stream)
    assert reply.status_code == 200 and reply.headers["X-Tomato-Provider"] != name
    assert not stream or events_of(reply)[-1] == "[DONE]"


def test_all_but_one_may_fail():
    reply = chat(new_key(), headers=fail("mock-a", "mock-b"))
    assert text_of(reply) and reply.headers["X-Tomato-Provider"] == "mock-c"


def test_all_fail_gives_a_clear_error():
    reply = chat(new_key(), headers=fail(*PROVIDERS))
    assert reply.status_code == 503 and reply.json()["error"]["code"] == "all_providers_failed"


def test_named_model_falls_back_too():
    reply = chat(new_key(), model="mock-large", headers=fail("mock-c"))
    assert text_of(reply) and reply.headers["X-Tomato-Fallback"] == "true"


def test_unknown_chaos_provider_changes_nothing():
    assert chat(new_key(), headers=fail("nobody")).headers["X-Tomato-Fallback"] == "false"


def test_policies_choose_different_models():
    key = new_key()
    assert chat(key, model="bulk-summaries").headers["X-Tomato-Model"] == "mock-small"     # cheapest
    assert chat(key, model="careful-answers").headers["X-Tomato-Model"] == "mock-large"    # best quality
    assert chat(key, model="some-unknown-model").headers["X-Tomato-Model"] == "mock-small"  # the team's policy


def test_breaker_opens_and_only_for_this_team():
    key, client = new_key(), admin()
    for _ in range(4):
        assert chat(key, model="mock-small", headers=fail("mock-a")).status_code == 200
    last = trace_of(client, chat(key, model="mock-small", headers=fail("mock-a")))
    assert last["attempts"][0]["result"] == "skipped, breaker open" and last["fallback"]
    # Another team, and this team without the header, still reach the provider.
    assert chat(new_key(), model="mock-small").headers["X-Tomato-Provider"] == "mock-a"
    assert chat(key, model="mock-small").headers["X-Tomato-Provider"] == "mock-a"


def test_many_chaos_requests_at_once():
    key = new_key()
    with ThreadPoolExecutor(20) as pool:
        replies = list(pool.map(lambda n: chat(key, f"Q{n}", headers=fail(PROVIDERS[n % 3])), range(40)))
    assert [reply.status_code for reply in replies] == [200] * 40
