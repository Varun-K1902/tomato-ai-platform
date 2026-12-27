"""What the gateway gives up when it is busy, and what it never loses. No running platform is needed."""
import asyncio
import json
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis.asyncio as redis

from gateway import background, embeddings
from gateway.guardrails import TopicPolicy
from gateway.load import BUSY_AT, CountOpenRequests, Load


class SlowEmbedder(embeddings.Embedder):
    """The real waiting rules, with a fake model that needs 0.1 seconds."""

    def __init__(self, open_requests: int):
        self.load = Load()
        self.load.open_requests = open_requests
        self.pool, self.recent, self.running = ThreadPoolExecutor(2), OrderedDict(), {}
        self.computed = []

    def _compute(self, text: str) -> list[float]:
        self.computed.append(text)
        time.sleep(0.1)
        return [1.0, 0.0]


async def test_quiet_gateway_waits_for_the_embedding():
    assert await SlowEmbedder(open_requests=1).embed_in_time(["a question"]) == [[1.0, 0.0]]


async def test_busy_gateway_stops_waiting_but_keeps_the_result():
    embedder = SlowEmbedder(open_requests=BUSY_AT + 1)
    with pytest.raises(TimeoutError):
        await embedder.embed_in_time(["a question"])
    assert await embedder.embed(["a question"]) == [[1.0, 0.0]] and embedder.computed == ["a question"]


async def test_busy_gateway_starts_one_embedding_at_a_time():
    embedder = SlowEmbedder(open_requests=BUSY_AT + 1)
    results = await asyncio.gather(*(embedder.embed([f"question {n}"]) for n in range(5)), return_exceptions=True)
    assert len(embedder.computed) == 1 and sum(isinstance(r, TimeoutError) for r in results) == 4


async def test_busy_gateway_still_checks_every_blocked_topic():
    asked = []

    async def is_about(conversation: str, topics: list[str]) -> bool:
        asked.append((conversation, topics))
        return True

    policy, topics = TopicPolicy(SlowEmbedder(open_requests=BUSY_AT + 1)), ["cricket betting", "politics"]
    assert await policy.find_blocked(topics, [{"role": "user", "content": "who will win the vote"}], is_about) == topics
    assert asked == [("user: who will win the vote", topics)]


async def test_open_requests_are_counted_even_after_an_error():
    load, seen = Load(), []

    async def app(scope, receive, send):
        seen.append(load.open_requests)
        raise ValueError

    with pytest.raises(ValueError):
        await CountOpenRequests(app, load)({"type": "http"}, None, None)
    assert seen == [1] and load.open_requests == 0


class RedisThatFailsTwice:
    """Just enough of a Redis pipeline for Background."""

    def __init__(self):
        self.failures, self.waiting, self.saved = 2, [], []

    def pipeline(self, transaction: bool):
        self.waiting = []
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def xadd(self, stream, fields, **_):
        self.waiting.append((stream, json.loads(fields["data"])))

    async def execute(self):
        if self.failures:
            self.failures -= 1
            raise redis.ConnectionError
        self.saved += self.waiting


async def test_traces_wait_while_redis_is_away(monkeypatch):
    monkeypatch.setattr(background, "RETRY_SECONDS", 0.01)
    fake = RedisThatFailsTwice()
    work = background.Background(fake)
    for number in range(3):
        work.publish("traces", {"id": number})
    await asyncio.sleep(0.2)
    await work.close()
    assert fake.saved == [("traces", {"id": number}) for number in range(3)] and work.dropped == 0
