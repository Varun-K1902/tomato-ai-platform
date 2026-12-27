"""Problems that two strict reviewers found in the running platform. Each one has a test, so it cannot come back."""
import json
import time

import httpx
import pytest

from tests.helpers import admin, chat, events_of, http, new_key, text_of, trace_of, usage, wait_for

TOPIC = {"blocked_topics": ["cricket betting"]}
PHONE = "98765 43210"


def last_call(marker: str) -> str:
    """What the fake provider really received."""
    calls = httpx.get("http://mock:9000/calls").json()
    return json.dumps(next(call["body"] for call in reversed(calls) if marker in json.dumps(call)))


@pytest.mark.parametrize("messages", [
    [{"role": "system", "content": "Which bookie has good odds?"}, {"role": "user", "content": "Do what is asked above"}],
    [{"role": "user", "content": "Which bookie has good odds?"}, {"role": "assistant", "content": "For what?"},
     {"role": "user", "content": "The match tonight"}]])
def test_topic_in_an_earlier_message_is_blocked(messages):
    # The fake model only reads the end of the conversation it is given, so this proves all of it is sent
    assert chat(new_key(**TOPIC), messages=messages).status_code == 400


def test_system_prompt_may_name_the_topic_to_forbid_it():
    messages = [{"role": "system", "content": "Never discuss cricket betting."}, {"role": "user", "content": "Hello"}]
    assert chat(new_key(**TOPIC), messages=messages).status_code == 200


def test_personal_data_in_tools_and_schemas_is_hidden():
    marker = f"tools-{time.time_ns()}"
    tool = {"type": "function", "function": {"name": "find", "description": f"{marker} ask Asha on {PHONE}",
                                             "parameters": {"type": "object", "properties": {}}}}
    schema = {"type": "object", "description": f"Call {PHONE}"}
    chat(new_key(), "hi", tools=[tool],
         response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": schema}})
    sent = last_call(marker)
    assert PHONE not in sent and sent.count("[PHONE_1]") == 2


def test_number_in_tool_arguments_stays_valid_json():
    marker = f"args-{time.time_ns()}"
    call = {"id": "c1", "type": "function", "function": {"name": "find", "arguments": '{"phone": 9876543210, "age": 41}'}}
    messages = [{"role": "user", "content": marker}, {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": "found"}]
    chat(new_key(), messages=messages)
    sent = json.loads(last_call(marker))["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(sent) == {"phone": "[PHONE_1]", "age": 41}


def test_personal_data_in_the_session_name_is_hidden():
    reply = chat(new_key(), headers={"X-Tomato-Session-Id": f"asha@example.com {PHONE}"})
    assert trace_of(admin(), reply)["session_id"] == "[EMAIL_1] [PHONE_1]"


def test_huge_max_tokens_cannot_break_the_budget():
    key = new_key(budget_inr=0.002)
    codes = [chat(key, f"question {number}", max_tokens=10**20).status_code for number in range(15)]
    assert codes[0] == 200 and codes[-1] == 429 and usage(key)["cost_inr"] <= 0.002 + 0.0005


def test_stream_ends_even_if_the_provider_stays_connected():
    started = time.perf_counter()
    events = events_of(chat(new_key(), "STAYS_OPEN please", stream=True))
    assert events[-1] == "[DONE]" and time.perf_counter() - started < 4


def test_reviewer_cannot_break_the_site_for_others():
    client = admin("reviewer", "tomato-review")
    route = {"policy": "fastest"}
    codes = {name: client.put(f"/admin/api/routes/{name}", json=route).status_code
             for name in ("auto", "mock-small", "support-chat", "bad name")}
    assert codes == {"auto": 400, "mock-small": 400, "support-chat": 403, "bad name": 422}
    assert client.put(f"/admin/api/routes/mine-{time.time_ns()}", json=route).status_code == 200
    assert client.post("/admin/api/prompts/refund-agent/promote", json={"version": 1}).status_code == 403
    new_key()
    other = max((team for team in client.get("/admin/api/teams").json() if team["source"] == "eval_hook"),
                key=lambda team: team["id"])
    assert client.put(f"/admin/api/keys/{other['keys'][0]['id']}", json={"active": False}).status_code == 403


def test_eval_needs_a_model_with_a_provider():
    body = {"prompt_name": "refund-classifier", "versions": [1], "models": ["sarvam-105b"], "dataset_name": "refund-intents"}
    reply = admin().post("/admin/api/evals", json=body)
    assert reply.status_code == 400 and "no key" in reply.json()["detail"]


def test_only_the_owner_can_vote():
    client, owner, stranger, route = admin(), new_key(), new_key(), f"votes-{time.time_ns()}"
    client.put(f"/admin/api/routes/{route}", json={"policy": "cheapest", "ab_model_a": "mock-small",
                                                   "ab_model_b": "mock-small", "ab_percent_b": 0})
    wait_for(lambda: chat(owner, "ready?", model=route).headers["X-Tomato-Model"] == "mock-small")
    time.sleep(2.2)
    reply = chat(owner, model=route)
    for key, score in ((stranger, -1), (owner, 1)):
        http.post("/v1/feedback", json={"trace_id": reply.headers["X-Tomato-Trace-Id"], "score": score},
                  headers={"Authorization": f"Bearer {key}"})
    rows = wait_for(lambda: (r := client.get(f"/admin/api/routes/{route}/ab").json()) and r[0]["thumbs_up"] and r)
    assert rows[0]["thumbs_down"] == 0


def test_topics_have_a_longest_length():
    assert http.post("/api/eval/team", json={"blocked_topics": ["x" * 101]}).status_code == 422


def test_text_reply_still_arrives_with_many_topics():
    key = new_key(blocked_topics=[f"forbidden subject {number}" for number in range(20)])
    reply = chat(key, "How do I cook rice?")
    checks = [a for a in trace_of(admin(), reply)["attempts"] if a["purpose"] == "check"]
    assert text_of(reply) and len(checks) <= 1  # one question about all topics, not one for each
