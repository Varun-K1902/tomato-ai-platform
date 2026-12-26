"""Reads messages from a Redis Stream. A message is removed only after our code has finished with it."""
import json
import logging
from collections.abc import AsyncIterator

import redis.asyncio as redis

log = logging.getLogger("worker.queue")
BATCH = 200
WAIT_MS = 5000


async def read_batches(client: redis.Redis, streams: list[str], group: str) -> AsyncIterator[tuple[str, list]]:
    """Yield (stream, [(message id, data)]). Yields ("", []) when nothing arrived, so callers can do other work."""
    for stream in streams:
        try:
            await client.xgroup_create(stream, group, id="0", mkstream=True)
        except redis.ResponseError as error:
            if "BUSYGROUP" not in str(error):  # the group already exists, which is fine
                raise
    # Start with messages we received before a crash but never finished ("0"), then take new ones (">").
    position = {stream: "0" for stream in streams}
    while True:
        replies = await client.xreadgroup(group, "worker-1", position, count=BATCH, block=WAIT_MS)
        if not replies:
            yield "", []
        for stream, messages in replies:
            if not messages:
                position[stream] = ">"
                continue
            if position[stream] != ">":
                position[stream] = messages[-1][0]
            yield stream, [(message_id, json.loads(fields["data"])) for message_id, fields in messages if fields]


async def finish(client: redis.Redis, stream: str, group: str, message_ids: list[str]) -> None:
    async with client.pipeline(transaction=True) as pipe:
        pipe.xack(stream, group, *message_ids)
        pipe.xdel(stream, *message_ids)
        await pipe.execute()
