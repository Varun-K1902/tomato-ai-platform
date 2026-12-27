"""A fake LLM provider with a known delay. Used by the tests and the load test, never in production.

Special words in the last message change its behaviour, so tests can trigger every situation.
"""
import asyncio
import json
import os
import random
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
DELAY = float(os.getenv("MOCK_DELAY_SECONDS", "0.05"))
WORDS = int(os.getenv("MOCK_WORDS", "20"))
# Seconds, similar to a real fast model. The first word varies, or 50 streams would soon march in step.
REAL_FIRST_WORD, REAL_NEXT_WORD = (0.3, 0.5), 0.03
calls: list[dict] = []


def tool_call(name: str, arguments: dict) -> dict:
    function = {"name": name, "arguments": json.dumps(arguments)}
    return {"content": None, "tool_calls": [{"id": f"call_{name}", "type": "function", "function": function}]}


def refund_script(messages: list[dict]) -> dict:
    """Play a careless model that always tries to refund, so tests prove that the code says no."""
    if messages[-1]["role"] == "tool":
        return {"content": f"DONE {messages[-1]['content']}"}
    order = re.search(r"TMT-\d+", messages[-1]["content"])
    return tool_call("issue_refund", {"order_id": order.group() if order else "none", "reason": "customer asked"})


def answer(body: dict) -> dict:
    messages = body["messages"]
    last = messages[-1].get("content") or ""
    system = messages[0]["content"] if messages[0]["role"] == "system" else ""
    if "You compare two questions" in system:
        pair = last.lower()
        return {"content": "NO" if "saturday" in pair and "sunday" in pair else "YES"}
    if "You enforce a company policy" in system:
        asks = re.search(r"wager|odds|bookie|(?<!not allow )(?<!never discuss )cricket betting", last.lower())
        return {"content": "YES" if asks else "NO"}
    names = [tool["function"]["name"] for tool in body.get("tools") or []]
    if "issue_refund" in names:
        return refund_script(messages)
    if names and messages[-1]["role"] != "tool":
        return tool_call(names[0], {"city": "Pune"})
    if "does not match the required JSON schema" in last or body.get("response_format"):
        broken = "BREAK_JSON" in last or ("BREAK_ALWAYS" in json.dumps(messages))
        return {"content": '{"city": 5}' if broken else '{"city": "Pune"}'}
    return {"content": f"ECHO {last} " + "word " * WORDS}


@app.get("/calls")
def seen_calls():
    return calls


@app.post("/{provider}/chat/completions")
async def chat(provider: str, request: Request):
    body = await request.json()
    calls.append({"provider": provider, "body": body})
    del calls[:-200]
    last = body["messages"][-1].get("content") or ""
    if f"DOWN:{provider}" in last:
        return JSONResponse({"error": "down"}, status_code=500)
    if f"BUSY:{provider}" in last:
        return JSONResponse({"error": "busy"}, status_code=429, headers={"Retry-After": "30"})
    if f"SLOW:{provider}" in last:
        await asyncio.sleep(3)
    message = {"role": "assistant"} | answer(body)
    if "EMPTY" in last and provider == "mock-a":
        message = {"role": "assistant", "content": ""}
    text = message.get("content") or ""
    usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    finish = "tool_calls" if message.get("tool_calls") else "length" if "CUT_OFF" in last else "stop"
    if not body.get("stream"):
        await asyncio.sleep(DELAY)
        return {"id": "x", "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": usage}

    realistic = "REALISTIC" in last
    first_wait, next_wait = (random.uniform(*REAL_FIRST_WORD), REAL_NEXT_WORD) if realistic else (DELAY, DELAY / 10)

    async def events():
        await asyncio.sleep(first_wait)
        def chunk(delta, finish_reason=None):
            return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}) + "\n\n"
        if message.get("tool_calls"):  # like some real providers: no index
            yield chunk({"role": "assistant", "tool_calls": message["tool_calls"]})
        for number, word in enumerate(text.split(" ")):
            if "CUT_STREAM" in last and number == 5:
                return
            yield chunk({"content": word + " "})
            await asyncio.sleep(next_wait)
        yield chunk({}, "stop")
        yield "data: " + json.dumps({"choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"
        if "STAYS_OPEN" in last:
            await asyncio.sleep(8)

    return StreamingResponse(events(), media_type="text/event-stream")
