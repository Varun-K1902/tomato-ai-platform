"""Work that happens after the caller has their answer. Nothing here can slow a request down."""
import asyncio
import json
import logging

import redis.asyncio as redis

log = logging.getLogger("gateway.background")
MAX_WAITING = 10_000         # traces kept in memory if Redis is slow. More are dropped and counted.
BATCH = 200
MAX_STREAM_LENGTH = 200_000  # old records are trimmed so Redis cannot fill up


class Background:
    def __init__(self, redis_client: redis.Redis):
        self.redis = redis_client
        self.queue: asyncio.Queue = asyncio.Queue(MAX_WAITING)
        self.dropped = 0
        self.tasks: set[asyncio.Task] = set()
        self.sender = asyncio.create_task(self._send_forever())

    def publish(self, stream: str, message: dict) -> None:
        """Add to the in-memory queue and return at once. The hot path ends here."""
        try:
            self.queue.put_nowait((stream, json.dumps(message, ensure_ascii=False)))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped % 100 == 1:
                log.error("Trace queue is full, dropped so far: %s", self.dropped)

    def run(self, coroutine) -> None:
        """Start a small task and keep a reference, so Python does not discard it halfway."""
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("Background task failed", exc_info=task.exception())

    async def _send_forever(self) -> None:
        while True:
            batch = [await self.queue.get()]
            while len(batch) < BATCH and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            await self._send(batch)

    async def _send(self, batch: list[tuple[str, str]]) -> None:
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for stream, data in batch:
                    pipe.xadd(stream, {"data": data}, maxlen=MAX_STREAM_LENGTH, approximate=True)
                await pipe.execute()
        except redis.RedisError:
            self.dropped += len(batch)
            log.error("Redis unavailable, dropped %s records", len(batch))
            await asyncio.sleep(1)

    async def close(self) -> None:
        """Send what is left before shutting down."""
        while not self.queue.empty():
            await self._send([self.queue.get_nowait()])
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=5)
        self.sender.cancel()
