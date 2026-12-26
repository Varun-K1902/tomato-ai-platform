"""M1: the gateway behaves like OpenAI's API, checked with OpenAI's own library."""
import openai
import pytest

from tests.helpers import chat, events_of, http, new_key, sdk, usage

WEATHER = [{"type": "function", "function": {"name": "get_weather", "parameters": {
    "type": "object", "properties": {"city": {"type": "string"}}}}}]
HELLO = [{"role": "user", "content": "Hello"}]


def test_normal_reply():
    reply = sdk(new_key()).chat.completions.create(model="auto", messages=HELLO)
    assert "ECHO Hello" in reply.choices[0].message.content
    assert reply.object == "chat.completion" and reply.choices[0].finish_reason == "stop"
    assert reply.usage.total_tokens == reply.usage.prompt_tokens + reply.usage.completion_tokens == 18


def test_streamed_reply():
    chunks = list(sdk(new_key()).chat.completions.create(model="auto", messages=HELLO, stream=True))
    assert "ECHO Hello" in "".join(chunk.choices[0].delta.content or "" for chunk in chunks)  # no chunk without choices
    assert len(chunks) > 5 and chunks[-1].choices[0].finish_reason == "stop"
    assert len({chunk.id for chunk in chunks}) == 1


def test_stream_usage_only_when_asked():
    reply = chat(new_key(), stream=True, stream_options={"include_usage": True})
    events = events_of(reply)
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert events[-1] == "[DONE]" and events[-2]["choices"] == [] and events[-2]["usage"]["total_tokens"] == 18


def test_tool_call_and_result():
    client = sdk(new_key())
    first = client.chat.completions.create(model="auto", messages=HELLO, tools=WEATHER)
    call = first.choices[0].message.tool_calls[0]
    assert first.choices[0].finish_reason == "tool_calls" and call.function.name == "get_weather"
    messages = [*HELLO, first.choices[0].message, {"role": "tool", "tool_call_id": call.id, "content": "31 degrees"}]
    second = client.chat.completions.create(model="auto", messages=messages, tools=WEATHER)
    assert "31 degrees" in second.choices[0].message.content


def test_streamed_tool_call():
    with sdk(new_key()).chat.completions.stream(model="auto", messages=HELLO, tools=WEATHER) as stream:
        choice = stream.get_final_completion().choices[0]
    assert choice.finish_reason == "tool_calls" and choice.message.tool_calls[0].function.arguments == '{"city": "Pune"}'


def test_every_provider_works_by_name():
    key = new_key()
    for model in ("mock-small", "mock-medium", "mock-large"):
        assert chat(key, model=model).json()["model"] == model


@pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic abc"}])
def test_bad_key(header):
    reply = http.post("/v1/chat/completions", json={"messages": HELLO}, headers=header)
    assert reply.status_code == 401 and reply.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize("body", [
    {}, {"messages": []}, {"messages": "hi"}, {"messages": [{"role": "robot", "content": "x"}]},
    {"messages": [{"role": "user", "content": 5}]}, {"messages": [{"role": "user", "content": [5]}]},
    {"messages": HELLO, "n": 3}, {"messages": HELLO, "max_tokens": -1}, {"messages": HELLO, "stream_options": "x"},
    {"messages": HELLO, "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "banana"}}}}])
def test_bad_requests_get_a_clear_400(body):
    reply = http.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {new_key()}"})
    assert reply.status_code == 400 and reply.json()["error"]["message"]


def test_body_that_is_not_json():
    reply = http.post("/v1/chat/completions", content=b"{oops", headers={"Authorization": f"Bearer {new_key()}"})
    assert reply.status_code == 400


def test_error_type_in_openai_library():
    with pytest.raises(openai.AuthenticationError):
        sdk("tmt_wrong").chat.completions.create(model="auto", messages=HELLO)


def test_text_parts_are_accepted():
    parts = [{"role": "user", "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": "there"}]}]
    assert "Hello\nthere" in chat(new_key(), messages=parts).json()["choices"][0]["message"]["content"]


def test_usage_matches_the_replies():
    key = new_key()
    replies = [chat(key, f"Question number {number}", stream=number % 2 == 0, stream_options={"include_usage": True})
               for number in range(6)]
    counted = sum(events_of(r)[-2]["usage"]["total_tokens"] if "event-stream" in r.headers["content-type"]
                  else r.json()["usage"]["total_tokens"] for r in replies)
    assert usage(key)["tokens"] == counted == 6 * 18
