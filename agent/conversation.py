"""The agent loop: ask the model, run the tool it chose, show it the result, repeat until it answers."""
import json
import logging

import openai

from agent.refunds import RefundDesk
from shared.clock import india_now

log = logging.getLogger("agent")
MODEL_ROUTE = "careful-answers"
PROMPT_NAME = "refund-agent"
MAX_STEPS = 8                # stops a confused model from looping forever
MAX_TOKENS = 500

ORDER_ID = {"type": "string", "description": "For example TMT-1001"}


def _tool(name: str, description: str, properties: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}


TOOLS = [
    _tool("get_order", "Look up one order of the logged-in customer.", {"order_id": ORDER_ID}),
    _tool("check_refund_policy", "Check if an order can be refunded, and how much.", {"order_id": ORDER_ID}),
    _tool("issue_refund", "Pay the refund. Only after check_refund_policy says the order is eligible.",
          {"order_id": ORDER_ID, "reason": {"type": "string", "description": "One short sentence"}}),
    _tool("hand_over_to_human", "Pass the chat to a human colleague.",
          {"summary": {"type": "string", "description": "What the colleague needs to know"}}),
]


async def run_tool(desk: RefundDesk, name: str, arguments: str) -> dict:
    """Run one tool. Problems go back to the model as text, so it can correct itself."""
    try:
        values = json.loads(arguments or "{}")
        if name == "get_order":
            return await desk.get_order(str(values["order_id"]))
        if name == "check_refund_policy":
            return await desk.check_refund_policy(str(values["order_id"]))
        if name == "issue_refund":
            return await desk.issue_refund(str(values["order_id"]), str(values.get("reason", "")))
        if name == "hand_over_to_human":
            return {"handed_over": True, "message": "A human colleague will reply within 10 minutes."}
    except (ValueError, KeyError, TypeError):
        return {"error": "The tool arguments were not valid. Check the names and try again."}
    return {"error": f"There is no tool called {name}."}


async def reply_to(client: openai.AsyncOpenAI, desk: RefundDesk, history: list[dict], text: str) -> tuple[str, list[dict]]:
    """Handle one customer message. Returns (reply, steps) and adds everything to the history."""
    history.append({"role": "user", "content": text})
    prompt = {"name": PROMPT_NAME, "variables": {"today": f"{india_now():%d %b %Y}", "customer_id": desk.customer_id}}
    steps: list[dict] = []
    for _ in range(MAX_STEPS):
        raw = await client.chat.completions.with_raw_response.create(
            model=MODEL_ROUTE, messages=history, tools=TOOLS, temperature=0, max_tokens=MAX_TOKENS,
            extra_body={"prompt": prompt}, extra_headers={"X-Tomato-Session-Id": desk.session_id})
        message = raw.parse().choices[0].message
        steps.append({"kind": "model", "trace_id": raw.headers.get("X-Tomato-Trace-Id"),
                      "provider": raw.headers.get("X-Tomato-Provider"), "model": raw.headers.get("X-Tomato-Model"),
                      "fallback": raw.headers.get("X-Tomato-Fallback") == "true"})
        history.append(message.model_dump(exclude_none=True, include={"role", "content", "tool_calls"}))
        if not message.tool_calls:
            return message.content or "", steps
        for call in message.tool_calls:
            result = await run_tool(desk, call.function.name, call.function.arguments)
            steps.append({"kind": "tool", "name": call.function.name, "arguments": call.function.arguments,
                          "result": result})
            history.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, ensure_ascii=False,
                                                                                          default=str)})
    log.warning("Stopped after %s steps, session=%s", MAX_STEPS, desk.session_id)
    apology = "I could not finish this safely, so I am passing you to a human colleague."
    history.append({"role": "assistant", "content": apology})
    return apology, steps
