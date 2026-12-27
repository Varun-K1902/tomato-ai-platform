"""Connections to Postgres and Redis, shared by every service."""
import json

import asyncpg
import redis.asyncio as redis

from shared import settings

# The admin site raises this number after every change, and every request reads it.
CONFIG_VERSION_KEY = "config:version"


async def _use_json(connection: asyncpg.Connection) -> None:
    """Let us pass and receive normal Python objects for JSONB columns."""
    await connection.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def connect_postgres(max_size: int = 10, min_size: int = 1) -> asyncpg.Pool:
    """min_size connections are opened at the start and stay open. The rest open when needed, which takes a moment."""
    return await asyncpg.create_pool(
        settings.DATABASE_URL, min_size=min_size, max_size=max_size, init=_use_json, command_timeout=10
    )


def connect_redis() -> redis.Redis:
    # Short timeouts: a slow Redis must not make every request slow.
    return redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=1, socket_connect_timeout=1)


def connect_redis_worker() -> redis.Redis:
    """Workers wait for new messages for a few seconds, so they need a longer timeout."""
    return redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=30)
