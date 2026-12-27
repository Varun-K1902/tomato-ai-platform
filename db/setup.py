"""Creates the tables and starting data. Runs once every time the platform starts, and is safe to repeat."""
import asyncio
import logging
from pathlib import Path

import asyncpg

from db import seed_data as data
from shared import settings
from shared.keys import derived_key, hash_key, visible_prefix
from shared.money import rupees_to_nano

log = logging.getLogger("setup")


async def add_models(db: asyncpg.Connection) -> None:
    models = data.MODELS + (data.MOCK_MODELS if settings.MOCK_PROVIDERS else [])
    prices = data.PRICES + (data.MOCK_PRICES if settings.MOCK_PROVIDERS else [])
    await db.executemany(
        """INSERT INTO models (name, provider, upstream_id, quality, typical_latency_ms, thinks, json_schema)
           VALUES ($1, $2, $3, $4, $5, $6, $7)
           ON CONFLICT (name) DO UPDATE SET typical_latency_ms = EXCLUDED.typical_latency_ms""", models)
    await db.executemany(
        """INSERT INTO model_prices (model, starts_on, input_usd_per_1m, output_usd_per_1m)
           VALUES ($1, $2, $3::text::numeric, $4::text::numeric) ON CONFLICT DO NOTHING""", prices)
    await db.executemany("INSERT INTO routes (name, policy) VALUES ($1, $2) ON CONFLICT DO NOTHING", data.ROUTES)


async def add_team(db: asyncpg.Connection, team: tuple, key: str) -> None:
    name, source, policy, budget, rpm = team
    team_id = await db.fetchval(
        """INSERT INTO teams (name, source, policy, budget_nano) VALUES ($1, $2, $3, $4)
           ON CONFLICT (name) DO UPDATE SET source = EXCLUDED.source RETURNING id""",
        name, source, policy, rupees_to_nano(budget))
    await db.execute(
        """INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, $2, $3, $4)
           ON CONFLICT (key_hash) DO NOTHING""", team_id, hash_key(key), visible_prefix(key), rpm)


async def add_prompts(db: asyncpg.Connection) -> None:
    for name, description, versions in data.PROMPTS:
        await db.execute("INSERT INTO prompts VALUES ($1, $2) ON CONFLICT DO NOTHING", name, description)
        for number, template in enumerate(versions, start=1):
            await db.execute(
                """INSERT INTO prompt_versions (prompt_name, version, template, created_by)
                   VALUES ($1, $2, $3, 'setup') ON CONFLICT DO NOTHING""", name, number, template)
        await db.execute("""INSERT INTO prompt_labels (prompt_name, label, version) VALUES ($1, 'production', 1)
                            ON CONFLICT DO NOTHING""", name)


async def add_dataset(db: asyncpg.Connection) -> None:
    new = await db.fetchval("""INSERT INTO datasets VALUES ($1, 'Customer messages with the correct queue')
                               ON CONFLICT DO NOTHING RETURNING name""", data.DATASET)
    if new:
        await db.executemany("INSERT INTO dataset_items (dataset_name, variables, expected) VALUES ($1, $2, $3)",
                             [(data.DATASET, {"message": text}, label) for text, label in data.DATASET_ITEMS])


async def main() -> None:
    from shared.stores import connect_postgres
    pool = await connect_postgres(max_size=1)
    async with pool.acquire() as db, db.transaction():
        await db.execute((Path(__file__).parent / "schema.sql").read_text(encoding="utf-8"))
        await add_models(db)
        for team, key in zip(data.SYSTEM_TEAMS, (settings.AGENT_TEAM_KEY, settings.EVAL_TEAM_KEY)):
            await add_team(db, team, key)
        for team in data.DEMO_TEAMS:
            await add_team(db, team, derived_key(team[0]))
        await add_prompts(db)
        await add_dataset(db)
    await pool.close()
    log.info("Database is ready")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
