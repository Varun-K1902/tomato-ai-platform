"""Reads teams, models, routes and prompts for the hot path.

Lookup order: this process's memory, then Redis, then Postgres.
Every change in the admin site raises "config:version". Copies are stored under that number, so after a change nobody
finds an old copy, not even one that a slow gateway writes back late.
"""
import json
import logging
import time

import asyncpg
import redis.asyncio as redis

from shared.clock import india_today
from shared.stores import CONFIG_VERSION_KEY

log = logging.getLogger("gateway.config")
MEMORY_SECONDS = 2
REDIS_SECONDS = 300

TEAM_SQL = """
    SELECT k.id AS key_id, k.rpm, t.id AS team_id, t.name, t.policy, t.budget_nano, t.token_budget,
           t.blocked_topics, t.cache_enabled, t.cache_threshold, t.cache_ttl_seconds
    FROM api_keys k JOIN teams t ON t.id = k.team_id
    WHERE k.key_hash = $1 AND k.active"""

# The newest price that has already started
MODELS_SQL = """
    SELECT DISTINCT ON (m.name) m.*, p.input_usd_per_1m::text AS input_usd, p.output_usd_per_1m::text AS output_usd
    FROM models m JOIN model_prices p ON p.model = m.name AND p.starts_on <= $1
    WHERE m.enabled ORDER BY m.name, p.starts_on DESC"""

PROMPT_SQL = """
    SELECT v.version, v.template FROM prompt_versions v
    LEFT JOIN prompt_labels l ON l.prompt_name = v.prompt_name AND l.label = 'production'
    WHERE v.prompt_name = $1 AND v.version = COALESCE($2, l.version)"""


class ConfigStore:
    def __init__(self, postgres: asyncpg.Pool, redis_client: redis.Redis):
        self.postgres = postgres
        self.redis = redis_client
        self.memory: dict[str, tuple[float, object]] = {}
        self.version = 0

    def use_version(self, version: int) -> None:
        """Forget all copies if something was changed since we last looked."""
        if version > self.version:
            self.version = version
            self.memory.clear()

    async def team_for_key(self, key_hash: str) -> dict | None:
        async def load():
            row = await self.postgres.fetchrow(TEAM_SQL, key_hash)
            return dict(row) if row else None
        return await self._cached(f"key:{key_hash}", load)

    async def models(self) -> dict[str, dict]:
        async def load():
            rows = await self.postgres.fetch(MODELS_SQL, india_today())
            return {row["name"]: dict(row) for row in rows}
        return await self._cached("models", load) or {}

    async def routes(self) -> dict[str, dict]:
        async def load():
            return {row["name"]: dict(row) for row in await self.postgres.fetch("SELECT * FROM routes")}
        return await self._cached("routes", load) or {}

    async def prompt(self, name: str, version: int | None) -> dict | None:
        async def load():
            row = await self.postgres.fetchrow(PROMPT_SQL, name, version)
            return dict(row) if row else None
        return await self._cached(f"prompt:{name}:{version or 'production'}", load)

    async def _cached(self, name: str, load):
        saved = self.memory.get(f"config:{self.version}:{name}")
        if saved and saved[0] > time.monotonic():
            return saved[1]
        await self._read_version()
        key = f"config:{self.version}:{name}"
        value = await self._from_redis(key)
        if value is None:
            value = await load()
            if value is not None:
                await self._to_redis(key, value)
        if value is not None:  # never remember "not found", or a brand new key would be refused
            self.memory[key] = (time.monotonic() + MEMORY_SECONDS, value)
        return value

    async def _read_version(self) -> None:
        try:
            self.use_version(int(await self.redis.get(CONFIG_VERSION_KEY) or 0))
        except redis.RedisError:
            log.warning("Redis unavailable, config may be up to %s seconds old", MEMORY_SECONDS)

    async def _from_redis(self, key: str):
        try:
            text = await self.redis.get(key)
        except redis.RedisError:
            log.warning("Redis unavailable, reading config from Postgres")
            return None
        return json.loads(text) if text else None

    async def _to_redis(self, key: str, value) -> None:
        try:
            await self.redis.set(key, json.dumps(value, default=str), ex=REDIS_SECONDS)
        except redis.RedisError:
            log.warning("Redis unavailable, config not shared")
