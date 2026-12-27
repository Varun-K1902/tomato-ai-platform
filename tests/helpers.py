"""Shared helpers. The tests talk to the running platform over HTTP, exactly like a real client."""
import json
import os
import time

import httpx
import openai

BASE_URL = os.getenv("BASE_URL", "http://caddy")
http = httpx.Client(base_url=BASE_URL, timeout=60)


def new_key(**settings) -> str:
    reply = http.post("/api/eval/team", json=settings)
    assert reply.status_code == 200, reply.text
    assert list(reply.json()) == ["api_key"]
    return reply.json()["api_key"]


def chat(key: str, text: str = "Hello", headers: dict | None = None, **fields) -> httpx.Response:
    body = {"model": "auto", "messages": [{"role": "user", "content": text}]} | fields
    return http.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"} | (headers or {}))


def text_of(reply: httpx.Response) -> str:
    assert reply.status_code == 200, reply.text
    return reply.json()["choices"][0]["message"]["content"]


def events_of(reply: httpx.Response) -> list:
    """The data lines of a streamed reply. The last one must be [DONE]."""
    lines = [line[6:] for line in reply.text.split("\n") if line.startswith("data: ")]
    return [line if line == "[DONE]" else json.loads(line) for line in lines]


def usage(key: str) -> dict:
    return http.get("/v1/usage", headers={"Authorization": f"Bearer {key}"}).json()


def sdk(key: str) -> openai.OpenAI:
    return openai.OpenAI(base_url=f"{BASE_URL}/v1", api_key=key)


def admin(username: str = "admin", password: str = "admin-test") -> httpx.Client:
    client = httpx.Client(base_url=BASE_URL, timeout=60, headers={"X-Requested-With": "tomato-admin"})
    assert client.post("/admin/api/login", json={"username": username, "password": password}).status_code == 200
    return client


def mcp_call(name: str, arguments: dict, token: str = "tomato-mcp-readonly") -> httpx.Response:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    return http.post("/mcp", json=body, headers=headers)


def wait_for(check, seconds: float = 20):
    """Traces arrive a moment later, because they never block a request."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.3)
    raise AssertionError("This did not happen in time")


def trace_of(client: httpx.Client, reply: httpx.Response) -> dict:
    def load():
        found = client.get(f"/admin/api/traces/{reply.headers['X-Tomato-Trace-Id']}")
        return found.json() if found.status_code == 200 else None
    return wait_for(load)
