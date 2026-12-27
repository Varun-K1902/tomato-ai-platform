"""Moves traces, feedback and usage from Redis into Postgres. If this stops, only reports are delayed."""
import asyncio
import logging
import time
from datetime import date

import asyncpg
import redis.asyncio as redis

from shared.stores import connect_postgres, connect_redis_worker
from workers.queue import finish, read_batches

log = logging.getLogger("worker.traces")
GROUP = "trace-worker"
USAGE_EVERY_SECONDS = 5
CLEAN_EVERY_SECONDS = 3600
KEEP_TRACES_DAYS = 60
MOST_TRACES = 300_000     # about 1 GB
# The records themselves are the problem. Trying the same batch again would fail forever.
# CardinalityViolation: two votes for one reply in the same batch.
BAD_RECORDS = (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError, asyncpg.CardinalityViolationError)

INSERT_TRACES = "INSERT INTO traces SELECT * FROM jsonb_populate_recordset(NULL::traces, $1) ON CONFLICT DO NOTHING"
INSERT_FEEDBACK = """
    INSERT INTO feedback (trace_id, team_id, score)
    SELECT vote.trace_id, vote.team_id, vote.score FROM jsonb_populate_recordset(NULL::feedback, $1) AS vote
    JOIN traces ON traces.id = vote.trace_id AND traces.team_id = vote.team_id   -- only for a team's own replies
    ON CONFLICT (trace_id) DO UPDATE SET score = EXCLUDED.score WHERE feedback.team_id = EXCLUDED.team_id"""


async def save(postgres: asyncpg.Pool, stream: str, records: list[dict]) -> None:
    sql = INSERT_TRACES if stream == "traces" else INSERT_FEEDBACK
    try:
        await postgres.execute(sql, records)
    except BAD_RECORDS:
        await save_one_by_one(postgres, sql, records)


async def save_one_by_one(postgres: asyncpg.Pool, sql: str, records: list[dict]) -> None:
    """One bad record must not block the good ones behind it."""
    for record in records:
        try:
            await postgres.execute(sql, [record])
        except BAD_RECORDS as error:
            log.error("Skipped a bad record: %s", error)


async def copy_usage(client: redis.Redis, postgres: asyncpg.Pool) -> None:
    """Copy today's totals. We write the total, not the difference, so repeating this is harmless."""
    for _ in range(await client.scard("usage:changed")):
        item = await client.spop("usage:changed")
        if not item:
            return
        team_id, day = item.split(":")
        totals = await client.hgetall(f"usage:day:{team_id}:{day}")
        try:
            await postgres.execute(
                """INSERT INTO usage_daily VALUES ($1, $2, $3, $4, $5) ON CONFLICT (team_id, day) DO UPDATE SET
                   requests = GREATEST(usage_daily.requests, EXCLUDED.requests),
                   tokens = GREATEST(usage_daily.tokens, EXCLUDED.tokens),
                   cost_nano = GREATEST(usage_daily.cost_nano, EXCLUDED.cost_nano)""",
                int(team_id), date.fromisoformat(day), *(int(totals.get(k, 0)) for k in ("requests", "tokens", "cost")))
        except (asyncpg.PostgresError, OSError):
            await client.sadd("usage:changed", item)  # try again next time
            raise


async def clean_up(postgres: asyncpg.Pool) -> None:
    await postgres.execute("DELETE FROM cache_entries WHERE expires_at < now()")
    await postgres.execute("DELETE FROM traces WHERE created_at < now() - make_interval(days => $1)", KEEP_TRACES_DAYS)
    await postgres.execute(
        "DELETE FROM traces WHERE created_at < (SELECT created_at FROM traces ORDER BY created_at DESC OFFSET $1 LIMIT 1)",
        MOST_TRACES)


async def main() -> None:
    postgres, client = await connect_postgres(max_size=2), connect_redis_worker()
    next_usage = next_clean = 0.0
    async for stream, messages in read_batches(client, ["traces", "feedback"], GROUP):
        if messages:
            await save(postgres, stream, [record for _, record in messages])
            await finish(client, stream, GROUP, [message_id for message_id, _ in messages])
        now = time.monotonic()
        if now >= next_usage:
            await copy_usage(client, postgres)
            next_usage = now + USAGE_EVERY_SECONDS
        if now >= next_clean:
            await clean_up(postgres)
            next_clean = now + CLEAN_EVERY_SECONDS


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main())  # if it crashes, Docker restarts it and unfinished messages are read again
