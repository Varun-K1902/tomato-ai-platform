"""Work that happens after the caller has their answer. Nothing here can slow a request down."""
import asyncio
import json
import logging

import redis.asyncio as redis

from shared.clean_text import without_broken_characters

log = logging.getLogger("gateway.background")
MAX_WAITING = 10_000         # traces kept in memory while Redis is away. More are dropped and counted.
RETRY_SECONDS = 1
BATCH = 200
MAX_STREAM_LENGTH = 20_000   # old records are trimmed, so waiting traces cannot fill Redis (512 MB)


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
            message = without_broken_characters(message)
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
            while not await self._send(batch):  # new records wait in the queue meanwhile
                await asyncio.sleep(RETRY_SECONDS)

    async def _send(self, batch: list[tuple[str, str]]) -> bool:
        """Sending twice is safe: the workers ignore a record they already saved."""
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for stream, data in batch:
                    pipe.xadd(stream, {"data": data}, maxlen=MAX_STREAM_LENGTH, approximate=True)
                await pipe.execute()
            return True
        except redis.RedisError:
            log.error("Redis unavailable, %s records are waiting", len(batch) + self.queue.qsize())
            return False
        except Exception:  # sending this batch again cannot help, and one bad record must not stop all later ones
            self.dropped += len(batch)
            log.exception("Dropped %s records that cannot be sent", len(batch))
            return True

    async def close(self) -> None:
        """Send what is left before shutting down."""
        left = [self.queue.get_nowait() for _ in range(self.queue.qsize())]
        if left:
            await self._send(left)
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=5)
        self.sender.cancel()
