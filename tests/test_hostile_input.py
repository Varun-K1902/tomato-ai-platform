"""One request must never be able to freeze the gateway or make it open other addresses."""
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from gateway.errors import GatewayError
from gateway.guardrails import check_json, wanted_schema
from gateway.streaming import sse
from shared.pii import Redactor
from tests.helpers import admin, chat, http, new_key, text_of, trace_of

LONG = 200_000


@pytest.mark.parametrize("text", ["a" * LONG, "9" * LONG, " " * LONG, "a." * (LONG // 2), "a@" * (LONG // 2),
                                  "a@" + "a." * (LONG // 2) + "1", "one " * (LONG // 4), "one" + " " * LONG,
                                  "-" * LONG, "+9" * (LONG // 2), "98765 4321 " * (LONG // 11)])
def test_long_text_is_checked_quickly(text):
    started = time.perf_counter()
    Redactor().redact(text)
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("text", ["me@x.com-you@y.com", "a@b.com,c@d.com", "x" * 500 + "@mail.com", "a@b.com.c@d.com"])
def test_neighbouring_emails_are_all_hidden(text):
    assert "@" not in Redactor().redact(text)


def schema_of(**properties) -> dict:
    schema = {"type": "object", "properties": properties}
    return {"response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}}


@pytest.mark.parametrize("part", [
    {"$ref": "http://control:8001/admin/api/me"}, {"$ref": "file:///etc/passwd"}, {"pattern": "("}, {"type": "banana"},
    {"patternProperties": {"^(a+)+$": {}}}, {"unevaluatedProperties": False},
    {"$schema": "https://json-schema.org/draft/2020-12/schema"}, {"enum": ["x" * 60_000]}])
def test_unsafe_schemas_are_refused(part):
    with pytest.raises(GatewayError) as error:
        wanted_schema(schema_of(a=part))
    assert error.value.status == 400


DOUBLING = {f"a{n}": {"allOf": [{"$ref": f"#/$defs/a{n - 1}"}] * 2} for n in range(1, 40)} | {"a0": {}}


@pytest.mark.parametrize("schema", [
    {"properties": {"a": {"pattern": "^(a|aa)+$"}}}, {"$defs": DOUBLING, "$ref": "#/$defs/a39"},
    {"$schema": "https://json-schema.org/draft/2020-12/schema", "$defs": DOUBLING, "$ref": "#/$defs/a39"}])
def test_slow_schemas_are_stopped(schema):
    started = time.perf_counter()
    _, problem = check_json(json.dumps({"a": "a" * 60 + "!"}), schema)
    assert "too long" in problem and time.perf_counter() - started < 1


@pytest.mark.parametrize("reply, schema, is_valid", [
    ('```json\n{"a": "PIN 411001"}\n```', {"properties": {"a": {"pattern": r"\d{6}"}}}, True),
    ('{"a": "none"}', {"properties": {"a": {"pattern": r"\d{6}"}}}, False),
    ('{"a": 5}', {"$defs": {"n": {"type": "integer"}}, "properties": {"a": {"$ref": "#/$defs/n"}}}, True),
    ('{"a": "x"}', {"$id": "https://tomato.example/s", "$defs": {"n": {"type": "integer"}},
                    "properties": {"a": {"$ref": "#/$defs/n"}}}, False),
    ("[" * 100_000, {}, False), (" " * LONG + "x", {}, False)])
def test_normal_schemas_still_work(reply, schema, is_valid):
    assert (check_json(reply, schema)[1] is None) == is_valid


@pytest.mark.parametrize("schema", [{"$ref": "#/nowhere"}, {"$ref": "#"}])
def test_schema_pointing_nowhere_is_the_callers_mistake(schema):
    with pytest.raises(GatewayError) as error:
        check_json("{}", schema)
    assert error.value.status == 400


def test_huge_and_deep_requests_get_a_clear_error():
    key = new_key()
    huge = chat(key, "a" * 1_100_000)
    assert huge.status_code == 413 and huge.json()["error"]["code"] == "request_too_large"
    deep = http.post("/v1/chat/completions", content="[" * 100_000, headers={"Authorization": f"Bearer {key}"})
    assert deep.status_code == 400 and deep.json()["error"]["code"] == "invalid_json"
    assert chat(key, "still here").status_code == 200


def test_half_an_emoji_does_not_stop_the_traces():
    key = new_key()
    body = r'{"model": "auto", "messages": [{"role": "user", "content": "hi \ud83d and \u0000zero"}]}'
    reply = http.post("/v1/chat/completions", content=body, headers={"Authorization": f"Bearer {key}"})
    assert "hi ? and zero" in text_of(reply)
    assert "hi ? and zero" in trace_of(admin(), reply)["request_text"]
    assert trace_of(admin(), chat(key, "the next one"))


def test_half_an_emoji_from_a_provider_does_not_break_a_stream():
    assert sse({"content": "\ud83d ok"}) == b'data: {"content": "? ok"}\n\n'


def test_many_votes_at_once_do_not_stop_the_traces():
    key = new_key()
    headers = {"Authorization": f"Bearer {key}"}
    vote = {"trace_id": chat(key).headers["X-Tomato-Trace-Id"], "score": 1}
    with ThreadPoolExecutor(8) as pool:
        votes = list(pool.map(lambda _: http.post("/v1/feedback", json=vote, headers=headers), range(24)))
    assert {reply.status_code for reply in votes} == {200}
    assert trace_of(admin(), chat(key, "after the votes"))
