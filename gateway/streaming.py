"""Server-sent events: the format OpenAI uses to send a reply piece by piece."""
import json
import time
from collections.abc import Iterator

DONE = b"data: [DONE]\n\n"
REPLAY_CHARS = 40


def sse(data: dict) -> bytes:
    # errors="replace": a provider may cut an emoji in half, and that must not break the stream
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode(errors="replace")


class StreamCleaner:
    """Gives every provider's chunks the same shape and collects the full text as it passes."""

    def __init__(self, stream_id: str, model_name: str):
        self.base = {"id": f"chatcmpl-{stream_id}", "object": "chat.completion.chunk", "created": int(time.time()),
                     "model": model_name}
        self.text = ""
        self.tool_text = ""
        self.usage: dict | None = None
        self.finish_reason: str | None = None
        self.tool_index = -1

    def clean(self, chunk: dict) -> dict | None:
        """Return a chunk to forward, or None if there is nothing in it for the caller."""
        self.usage = chunk.get("usage") or self.usage
        if not chunk.get("choices"):
            return None
        choice = chunk["choices"][0]
        given = choice.get("delta") or {}
        delta = {key: given[key] for key in ("role", "content") if given.get(key) is not None}
        if given.get("tool_calls"):
            delta["tool_calls"] = [self._clean_tool_call(call) for call in given["tool_calls"]]
        self.text += delta.get("content", "")
        finish = choice.get("finish_reason")
        if finish:
            finish = "tool_calls" if self.tool_index >= 0 else finish
            self.finish_reason = finish
        if not delta and not finish:
            return None
        return self._chunk(delta, finish)

    def _clean_tool_call(self, call: dict) -> dict:
        if call.get("id") and call.get("index") is None:
            self.tool_index += 1  # some providers forget the index, which clients need to join the pieces
        elif call.get("index") is not None:
            self.tool_index = call["index"]
        self.tool_text += json.dumps(call.get("function") or {}, ensure_ascii=False)
        return call | {"index": max(self.tool_index, 0)}

    def usage_chunk(self, usage: dict) -> dict:
        return self.base | {"choices": [], "usage": usage}

    def _chunk(self, delta: dict, finish: str | None) -> dict:
        return self.base | {"choices": [{"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}]}

    def replay(self, reply: dict) -> Iterator[dict]:
        """Turn a finished reply into chunks. Used for cached and schema-checked replies."""
        message, finish = reply["choices"][0]["message"], reply["choices"][0]["finish_reason"]
        yield self._chunk({"role": "assistant", "content": ""}, None)
        content = message.get("content") or ""
        for start in range(0, len(content), REPLAY_CHARS):
            yield self._chunk({"content": content[start:start + REPLAY_CHARS]}, None)
        if message.get("tool_calls"):
            calls = [call | {"index": index} for index, call in enumerate(message["tool_calls"])]
            yield self._chunk({"tool_calls": calls}, None)
        yield self._chunk({}, finish)


def public_usage(usage: dict) -> dict:
    return {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")}


def error_event(message: str) -> bytes:
    return sse({"error": {"message": message, "type": "api_error", "param": None, "code": "stream_interrupted"}})
