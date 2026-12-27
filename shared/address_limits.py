"""Limits how often one internet address may do something, in fixed time windows."""
import time

import redis.asyncio as redis
from fastapi import HTTPException


def _window_key(name: str, address: str, seconds: int) -> str:
    return f"limit:{name}:{address}:{int(time.time() // seconds)}"


async def count_for_address(client: redis.Redis, name: str, address: str, seconds: int) -> None:
    key = _window_key(name, address, seconds)
    await client.incr(key)
    await client.expire(key, seconds)


async def limit_by_address(client: redis.Redis, name: str, address: str, allowed: int, seconds: int) -> None:
    if int(await client.get(_window_key(name, address, seconds)) or 0) >= allowed:
        raise HTTPException(429, "Too many tries from this address. Please wait and try again.")
