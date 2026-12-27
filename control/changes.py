"""Every change a person can make. Each one is written to the audit log and reaches the gateway within seconds."""
import asyncpg
import redis.asyncio as redis
from fastapi import HTTPException

from db.seed_data import ROUTES
from shared.keys import hash_key, new_api_key, visible_prefix

POLICIES = ("cheapest", "fastest", "best_quality")
# The "reviewer" login is public, so it may not change what other visitors or the live demo depend on.
OWN_ROUTES = {name for name, _ in ROUTES}
OWN_PROMPTS = {"refund-agent"}
# Settings a person may change on a team. Column names come only from this list, never from the request.
TEAM_FIELDS = ("policy", "budget_nano", "token_budget", "blocked_topics", "cache_enabled", "cache_threshold",
               "cache_ttl_seconds")


class Changes:
    def __init__(self, postgres: asyncpg.Pool, redis_client: redis.Redis):
        self.postgres = postgres
        self.redis = redis_client

    async def log(self, actor: str, action: str, target: str, details: dict | None = None) -> None:
        await self.postgres.execute("INSERT INTO audit_log (actor, action, target, details) VALUES ($1, $2, $3, $4)",
                                    actor, action, target, details or {})

    async def create_team(self, actor: str, name: str, rpm: int, source: str = "admin", **fields) -> tuple[int, str]:
        """Create a team with one key. The key is returned once and never stored."""
        fields = {key: value for key, value in fields.items() if key in TEAM_FIELDS and value is not None}
        columns = ["name", "source", *fields]
        marks = ", ".join(f"${number}" for number in range(1, len(columns) + 1))
        try:
            team_id = await self.postgres.fetchval(
                f"INSERT INTO teams ({', '.join(columns)}) VALUES ({marks}) RETURNING id", name, source, *fields.values())
        except asyncpg.UniqueViolationError as error:
            raise HTTPException(409, "A team with this name already exists.") from error
        key = await self._add_key(team_id, rpm)
        await self.log(actor, "create team", name)
        return team_id, key

    async def _add_key(self, team_id: int, rpm: int) -> str:
        key = new_api_key()
        await self.postgres.execute("INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, $2, $3, $4)",
                                    team_id, hash_key(key), visible_prefix(key), rpm)
        return key

    async def add_key(self, actor: str, team_id: int, rpm: int) -> str:
        name = await self._team_name(actor, team_id)
        key = await self._add_key(team_id, rpm)
        await self.log(actor, "add key", name, {"prefix": visible_prefix(key), "rpm": rpm})
        return key

    async def update_key(self, actor: str, key_id: int, rpm: int, active: bool) -> None:
        row = await self.postgres.fetchrow("SELECT team_id, prefix FROM api_keys WHERE id = $1", key_id)
        if not row:
            raise HTTPException(404, "No such key.")
        name = await self._team_name(actor, row["team_id"])
        await self.postgres.execute("UPDATE api_keys SET rpm = $2, active = $3 WHERE id = $1", key_id, rpm, active)
        await self._forget_team(row["team_id"])
        await self.log(actor, "change key", name, {"prefix": row["prefix"], "rpm": rpm, "active": active})

    async def update_team(self, actor: str, team_id: int, fields: dict) -> None:
        name = await self._team_name(actor, team_id)
        fields = {key: value for key, value in fields.items() if key in TEAM_FIELDS}
        if not fields:
            raise HTTPException(400, "Nothing to change.")
        changes = ", ".join(f"{column} = ${number}" for number, column in enumerate(fields, start=2))
        try:
            await self.postgres.execute(f"UPDATE teams SET {changes} WHERE id = $1", team_id, *fields.values())
        except asyncpg.CheckViolationError as error:
            raise HTTPException(400, "One of the values is outside its allowed range.") from error
        await self._forget_team(team_id)
        await self.log(actor, "change team", name, fields)

    async def _team_name(self, actor: str, team_id: int) -> str:
        row = await self.postgres.fetchrow("SELECT name, source FROM teams WHERE id = $1", team_id)
        if not row:
            raise HTTPException(404, "No such team.")
        if row["source"] != "admin" and actor != "admin":
            raise HTTPException(403, "Only the admin can change this team, because others use it. "
                                     "Create a new team to try this.")
        return row["name"]

    async def _forget_team(self, team_id: int) -> None:
        rows = await self.postgres.fetch("SELECT key_hash FROM api_keys WHERE team_id = $1", team_id)
        await self.redis.delete(*(f"config:key:{row['key_hash']}" for row in rows))

    async def update_route(self, actor: str, name: str, fields: dict) -> None:
        if name == "auto" or await self.postgres.fetchval("SELECT 1 FROM models WHERE name = $1", name):
            raise HTTPException(400, "This name is taken: 'auto' and model names cannot be routes.")
        if name in OWN_ROUTES and actor != "admin":
            raise HTTPException(403, "Only the admin can change the platform's own routes. Use a new name to try this.")
        try:
            await self.postgres.execute(
                """INSERT INTO routes (name, policy, ab_model_a, ab_model_b, ab_percent_b, shadow_model, shadow_percent)
                   VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (name) DO UPDATE SET policy = $2, ab_model_a = $3,
                   ab_model_b = $4, ab_percent_b = $5, shadow_model = $6, shadow_percent = $7""",
                name, fields["policy"], fields["ab_model_a"], fields["ab_model_b"], fields["ab_percent_b"],
                fields["shadow_model"], fields["shadow_percent"])
        except asyncpg.ForeignKeyViolationError as error:
            raise HTTPException(400, "One of the models does not exist.") from error
        await self.redis.delete("config:routes")
        await self.log(actor, "change route", name, fields)

    async def add_prompt_version(self, actor: str, name: str, template: str) -> int:
        """Old versions are never edited. A change is always a new version."""
        async with self.postgres.acquire() as db, db.transaction():
            await db.execute("INSERT INTO prompts (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
            await db.fetchrow("SELECT 1 FROM prompts WHERE name = $1 FOR UPDATE", name)  # one new version at a time
            version = await db.fetchval(
                """INSERT INTO prompt_versions (prompt_name, version, template, created_by)
                   SELECT $1, COALESCE(max(version), 0) + 1, $2, $3 FROM prompt_versions WHERE prompt_name = $1
                   RETURNING version""", name, template, actor)
        await self.log(actor, "add prompt version", name, {"version": version})
        return version

    async def promote(self, actor: str, name: str, version: int) -> None:
        """Make a version live. No deploy: the gateway reads the label."""
        if name in OWN_PROMPTS and actor != "admin":
            raise HTTPException(403, "Only the admin can change the live prompt of the refund agent. "
                                     "Try 'refund-classifier' or a new prompt.")
        old = await self.postgres.fetchval(
            "SELECT version FROM prompt_labels WHERE prompt_name = $1 AND label = 'production'", name)
        try:
            await self.postgres.execute(
                """INSERT INTO prompt_labels (prompt_name, label, version) VALUES ($1, 'production', $2)
                   ON CONFLICT (prompt_name, label) DO UPDATE SET version = $2, updated_at = now()""", name, version)
        except asyncpg.ForeignKeyViolationError as error:
            raise HTTPException(404, "No such prompt version.") from error
        await self.redis.delete(f"config:prompt:{name}:production")
        await self.log(actor, "promote prompt", name, {"from": old, "to": version})
