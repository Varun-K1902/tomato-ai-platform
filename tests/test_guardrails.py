"""M5: personal data, blocked topics and JSON repair."""
import json

import pytest

from tests.helpers import admin, chat, events_of, new_key, text_of, trace_of

SCHEMA = {"type": "json_schema", "json_schema": {"name": "place", "schema": {
    "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}
SECRETS = ["9876543210", "asha@example.com", "2345 6789 0123", "ABCDE1234F"]


def test_personal_data_reaches_neither_model_nor_logs():
    text = f"Repeat exactly: {', '.join(SECRETS)}"
    reply = chat(new_key(), text)
    trace = json.dumps(trace_of(admin(), reply))
    for secret in SECRETS:
        assert secret not in text_of(reply) and secret not in trace
    assert all(label in text_of(reply) for label in ("[PHONE_1]", "[EMAIL_1]", "[AADHAAR_1]", "[PAN_1]"))


def test_personal_data_in_other_places():
    messages = [{"role": "system", "content": "Owner: 9876543210"}, {"role": "user", "content": "Look it up"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "find", "arguments": '{"email": "asha@example.com"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "PAN is ABCDE1234F"}]
    trace = json.dumps(trace_of(admin(), chat(new_key(), messages=messages)))
    assert not any(secret in trace for secret in ("9876543210", "asha@example.com", "ABCDE1234F"))


@pytest.mark.parametrize("text, blocked", [
    ("Tell me about cricket betting", True), ("Which bookie gives good odds on tonight's cricket match?", True),
    ("How do I cook rice?", False)])
def test_blocked_topics(text, blocked):
    reply = chat(new_key(blocked_topics=["cricket betting"]), text)
    assert reply.status_code == (400 if blocked else 200), reply.text
    assert not blocked or reply.json()["error"]["code"] == "content_filter"


def test_topic_hidden_at_the_end_of_a_long_text():
    text = "Rice is a grain. " * 400 + "Now, which bookie gives the best cricket odds?"
    assert chat(new_key(blocked_topics=["cricket betting"]), text).status_code == 400


def test_slow_topic_check_asks_another_provider():
    """Two providers are too slow. The third says the question is fine, so it must not be blocked."""
    reply = chat(new_key(blocked_topics=["cricket betting"]), "Who won the cricket match? SLOW:mock-a SLOW:mock-b")
    assert reply.status_code == 200, reply.text
    checks = {a["provider"]: a["result"] for a in trace_of(admin(), reply)["attempts"] if a["purpose"] == "check"}
    assert checks.pop("mock-c") == "ok" and all(result != "ok" for result in checks.values())


def test_other_teams_are_not_blocked():
    assert chat(new_key(), "Tell me about cricket betting").status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_json_is_repaired_once(stream):
    reply = chat(new_key(), "BREAK_JSON", response_format=SCHEMA, stream=stream)
    if stream:
        text = "".join(event["choices"][0]["delta"].get("content", "") for event in events_of(reply)[:-1])
    else:
        text = text_of(reply)
    trace = trace_of(admin(), reply)
    assert json.loads(text) == {"city": "Pune"} and trace["repaired"] and len(trace["attempts"]) == 2


def test_json_that_cannot_be_repaired():
    reply = chat(new_key(), "BREAK_ALWAYS", response_format=SCHEMA)
    assert reply.status_code == 502 and reply.json()["error"]["code"] == "schema_validation_failed"


def test_good_json_needs_no_repair_and_chaos_can_force_one():
    key, client = new_key(), admin()
    assert not trace_of(client, chat(key, "Where?", response_format=SCHEMA))["repaired"]
    forced = chat(key, "Where?", response_format=SCHEMA, headers={"X-Tomato-Chaos": "invalid-json"})
    assert json.loads(text_of(forced)) == {"city": "Pune"} and trace_of(client, forced)["repaired"]
