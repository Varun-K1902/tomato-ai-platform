"""Talks to LLM providers. Each one offers an OpenAI-style API, but with small differences we smooth over here.

We use aiohttp here because it needs far less processor time per streamed word than httpx.
"""
import asyncio
import contextlib
import json
import os
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass

import aiohttp

from gateway.errors import ProviderError
from shared import settings
from shared.clean_text import without_broken_characters

DEFAULT_MAX_TOKENS = 1024
MOST_TOKENS = 32_000          # a higher wish is lowered to this, so one call cannot reserve endless budget
THINKING_HEADROOM = 512       # extra tokens so a "thinking" model still has room for its answer
CHARS_PER_TOKEN = 4           # rough estimate, used only when a provider sends no token count
START_SECONDS = 8             # a full reply gets this long, plus the time the slowest model needs for the wanted length
SLOWEST_TOKENS_PER_SECOND = 30
FULL_REPLY_SECONDS = 45
NEXT_CHUNK_SECONDS = 20
CONNECT_SECONDS = 3
CLOSE_SECONDS = 0.5           # a provider should end the connection right after its last word
LONGEST_LINE_BYTES = 1024 * 1024  # one streamed line can hold a whole tool call
ERROR_TEXT_LIMIT = 300
PASS_THROUGH = ("temperature", "top_p", "stop", "tools", "tool_choice", "seed", "presence_penalty",
                "frequency_penalty", "parallel_tool_calls", "response_format")
# Gemini needs a signature on every past tool call. This documented value is for calls made by other models.
GEMINI_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str
    requests_per_minute: int          # the provider's own limit. We move elsewhere before reaching it.
    unsupported: tuple[str, ...] = ()
    extra: tuple[tuple[str, object], ...] = ()


def _real_providers() -> list[Provider]:
    account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    return [
        Provider("cloudflare", f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1",
                 os.getenv("CLOUDFLARE_API_TOKEN", "") if account else "", 300, ("parallel_tool_calls",),
                 (("chat_template_kwargs", {"enable_thinking": False}),)),  # or Gemma thinks until it has no tokens left
        Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                 os.getenv("GEMINI_API_KEY", ""), 12, ("parallel_tool_calls", "seed")),
        Provider("sarvam", "https://api.sarvam.ai/v2", os.getenv("SARVAM_API_KEY", ""), 50,
                 ("parallel_tool_calls",), (("reasoning_effort", "none"),)),
        Provider("groq", "https://api.groq.com/openai/v1", os.getenv("GROQ_API_KEY", ""), 10),
    ]


def available_providers() -> dict[str, Provider]:
    """Providers that have a key. Tests swap in fake ones so they never spend real quota."""
    if settings.MOCK_PROVIDERS:
        names = ("mock-a", "mock-b", "mock-c")
        return {name: Provider(name, f"{settings.MOCK_PROVIDER_URL}/{name}", "mock", 1_000_000) for name in names}
    return {provider.name: provider for provider in _real_providers() if provider.api_key}


class ProviderClient:
    def __init__(self) -> None:
        self.providers = available_providers()
        self.http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=500), read_bufsize=LONGEST_LINE_BYTES)

    async def close(self) -> None:
        await self.http.close()

    async def complete(self, model: dict, body: dict) -> dict:
        """One full reply, in OpenAI's shape."""
        provider = self.providers[model["provider"]]
        timeout = aiohttp.ClientTimeout(total=reply_seconds(body), sock_connect=CONNECT_SECONDS)
        try:
            async with self.http.post(f"{provider.base_url}/chat/completions", timeout=timeout,
                                      headers=self._headers(provider), json=build_payload(provider, model, body)) as response:
                text = await response.text(errors="replace")
        except TimeoutError as error:
            raise ProviderError(504, "timed out", timed_out=True) from error
        except aiohttp.ClientError as error:
            raise ProviderError(502, f"connection failed: {type(error).__name__}") from error
        self._raise_for_status(response.status, text, response.headers)
        try:
            return clean_reply(without_broken_characters(json.loads(text)), model, body)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            raise ProviderError(502, "reply was not in the expected format") from error

    async def stream(self, model: dict, body: dict) -> AsyncIterator[dict]:
        """Yield OpenAI-style chunks as they arrive."""
        provider = self.providers[model["provider"]]
        payload = build_payload(provider, model, body) | {"stream": True, "stream_options": {"include_usage": True}}
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_SECONDS, sock_read=NEXT_CHUNK_SECONDS)
        finished = False
        try:
            async with self.http.post(f"{provider.base_url}/chat/completions", timeout=timeout,
                                      headers=self._headers(provider), json=payload) as response:
                if response.status != 200:
                    self._raise_for_status(response.status, await response.text(errors="replace"), response.headers)
                async for line in response.content:
                    if not line.startswith(b"data:"):
                        continue  # blank lines and comments
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        finished = True
                        with contextlib.suppress(TimeoutError):  # read to the end, so the connection can be used again
                            async with asyncio.timeout(CLOSE_SECONDS):
                                await response.content.read()
                        return
                    chunk = json.loads(data)
                    if chunk.get("error"):
                        raise ProviderError(502, f"failed mid-stream: {str(chunk['error'])[:ERROR_TEXT_LIMIT]}")
                    finished = finished or any(c.get("finish_reason") for c in chunk.get("choices") or [])
                    yield chunk
        except TimeoutError as error:
            if not finished:
                raise ProviderError(504, "timed out", timed_out=True) from error
        except (aiohttp.ClientError, ValueError) as error:
            if not finished:
                raise ProviderError(502, f"stream broke: {type(error).__name__}") from error
        if not finished:
            raise ProviderError(502, "stream ended early")

    @staticmethod
    def _headers(provider: Provider) -> dict[str, str]:
        return {"Authorization": f"Bearer {provider.api_key}"}

    @staticmethod
    def _raise_for_status(status: int, text: str, headers: Mapping[str, str]) -> None:
        if status == 200:
            return
        try:
            retry_after = float(headers.get("retry-after", ""))
        except ValueError:
            retry_after = None
        raise ProviderError(status, text[:ERROR_TEXT_LIMIT], retry_after)


def build_payload(provider: Provider, model: dict, body: dict) -> dict:
    """Send only fields this provider accepts. Unknown fields cause a 400 on some of them."""
    payload = {key: body[key] for key in PASS_THROUGH if body.get(key) is not None and key not in provider.unsupported}
    payload |= dict(provider.extra)
    payload["model"] = model["upstream_id"]
    payload["messages"] = [_clean_message(message, provider.name) for message in body["messages"]]
    payload["max_tokens"] = wanted_tokens(body)
    if model["thinks"]:
        payload["reasoning_effort"] = "low"
        payload["max_tokens"] += THINKING_HEADROOM
    if payload.get("response_format", {}).get("type") == "json_schema" and not model["json_schema"]:
        schema = payload.pop("response_format")["json_schema"].get("schema", {})
        rule = f"Reply with only a JSON value that matches this JSON schema, and nothing else:\n{json.dumps(schema)}"
        payload["messages"] = [{"role": "system", "content": rule}, *payload["messages"]]
    return payload


def wanted_tokens(body: dict) -> int:
    return min(body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS, MOST_TOKENS)


def reply_seconds(body: dict) -> float:
    """We cannot see a full reply growing. So a short answer gets a short limit, and we leave a stuck provider early."""
    return min(FULL_REPLY_SECONDS, START_SECONDS + wanted_tokens(body) / SLOWEST_TOKENS_PER_SECOND)


def _clean_message(message: dict, provider_name: str) -> dict:
    message = {key: value for key, value in message.items() if key in ("role", "content", "tool_calls", "tool_call_id")}
    if message["role"] == "developer":
        message["role"] = "system"
    content = message.get("content")
    if isinstance(content, list) and all(part.get("type") == "text" for part in content):
        message["content"] = "\n".join(part.get("text", "") for part in content)
    if message.get("content") is None:
        message["content"] = ""
    if provider_name == "gemini" and message.get("tool_calls"):
        message["tool_calls"] = [{"extra_content": GEMINI_SIGNATURE} | call for call in message["tool_calls"]]
    return message


def clean_reply(reply: dict, model: dict, body: dict) -> dict:
    """Keep the standard OpenAI fields, and treat an empty answer as a failure."""
    choice = reply["choices"][0]
    content, tool_calls = choice["message"].get("content"), choice["message"].get("tool_calls")
    if not content and not tool_calls:
        raise ProviderError(502, "empty reply", provider_is_healthy=True)
    message = {"role": "assistant", "content": content or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish = "tool_calls" if tool_calls else choice.get("finish_reason") or "stop"
    return {
        "id": reply.get("id") or f"chatcmpl-{int(time.time() * 1000)}", "object": "chat.completion",
        "created": int(time.time()), "model": model["name"],
        "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
        "usage": clean_usage(reply.get("usage"), body, content or json.dumps(tool_calls)),
    }


def clean_usage(usage: dict | None, body: dict, reply_text: str) -> dict:
    """Use the provider's own count. Estimate only if it sent none."""
    if not usage or usage.get("prompt_tokens") is None:
        prompt = max(1, len(json.dumps(body["messages"], ensure_ascii=False)) // CHARS_PER_TOKEN)
        completion = max(1, len(reply_text) // CHARS_PER_TOKEN)
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                "estimated": True}
    prompt = usage["prompt_tokens"]
    # Some providers leave hidden "thinking" tokens out of completion_tokens but include them in the total.
    completion = max(usage.get("completion_tokens") or 0, (usage.get("total_tokens") or 0) - prompt)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
