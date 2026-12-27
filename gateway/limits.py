"""Request limits and budgets.

Counting happens inside small Redis scripts. Redis runs a script without interruption,
so parallel requests can never both take the last free slot or the last rupee.
"""
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass

import asyncpg
import redis.asyncio as redis

from gateway.errors import GatewayError
from shared import settings
from shared.clock import india_now, india_today
from shared.money import nano_to_rupees, rupees_to_nano
from shared.stores import CONFIG_VERSION_KEY

log = logging.getLogger("gateway.limits")
RESERVATION_SECONDS = 120   # a crashed gateway cannot hold a team's budget for longer than this
DAY_KEY_SECONDS = 3 * 86400
MONTH_KEY_SECONDS = 40 * 86400

# Keeps the time of every request in the last minute, so "5 per minute" means exactly 5 in any 60 seconds.
RATE_LIMIT_SCRIPT = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - 60000)
redis.call('ZREM', KEYS[1], ARGV[2])  -- a request that is checked again must not count twice
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  if oldest[2] then return {0, oldest[2] + 60000 - now} end
  return {0, 60000}
end
redis.call('ZADD', KEYS[1], now, ARGV[2])
redis.call('PEXPIRE', KEYS[1], 60000)
return {1, 0}
"""

# Holds the estimated cost, or whatever is left if that is less. Returns 0 when nothing is left.
RESERVE_SCRIPT = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[2], 0, now)
local cost, tokens = 0, 0
for _, item in ipairs(redis.call('ZRANGE', KEYS[2], 0, -1)) do
  local c, t = string.match(item, '^(%d+):(%d+):')
  cost, tokens = cost + tonumber(c), tokens + tonumber(t)
end
local used = redis.call('HMGET', KEYS[1], 'cost', 'tokens')
local hold_cost, hold_tokens = tonumber(ARGV[3]), tonumber(ARGV[4])
if ARGV[1] ~= '' then
  local left = tonumber(ARGV[1]) - tonumber(used[1] or 0) - cost
  if left <= 0 then return '' end
  hold_cost = math.min(hold_cost, left)
end
if ARGV[2] ~= '' then
  local left = tonumber(ARGV[2]) - tonumber(used[2] or 0) - tokens
  if left <= 0 then return '' end
  hold_tokens = math.min(hold_tokens, left)
end
local member = string.format('%d:%d:%s', hold_cost, hold_tokens, ARGV[5])
redis.call('ZADD', KEYS[2], now + tonumber(ARGV[6]), member)
return member
"""


@dataclass
class Spend:
    cost_nano: int
    tokens: int


@dataclass
class Usage:
    """What Redis knows about a team at the start of a request."""
    allowed: bool               # False: the key is over its requests per minute
    wait_ms: float
    spend: Spend                # this month
    platform_today: int
    version: int                # of the settings, read here to save a trip


class Limits:
    def __init__(self, redis_client: redis.Redis, postgres: asyncpg.Pool):
        self.redis = redis_client
        self.postgres = postgres
        self.rate_limit = redis_client.register_script(RATE_LIMIT_SCRIPT)
        self.reserve_script = redis_client.register_script(RESERVE_SCRIPT)
        self.local_requests: dict[int, deque] = defaultdict(deque)

    async def read(self, team: dict, request_id: str) -> Usage:
        """Count this request and read the team's usage. It does not refuse anything yet: see refuse_if_over().

        Everything is read in one trip to Redis, because every trip adds to every request's waiting time.
        """
        key_id, rpm = team["key_id"], team["rpm"]
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                await self.rate_limit(keys=[f"rpm:{key_id}"], args=[rpm, request_id], client=pipe)
                pipe.hmget(self._month_key(team["team_id"]), "cost", "tokens")
                pipe.get(self._platform_key())
                pipe.get(CONFIG_VERSION_KEY)
                (allowed, wait_ms), (cost, tokens), platform_today, version = await pipe.execute()
        except redis.RedisError:
            log.error("Redis unavailable, using a limit inside this process only")
            allowed, wait_ms = self._check_rate_locally(key_id, rpm)
            cost, tokens, platform_today, version = 0, 0, 0, 0
        spend = await self._restore_month(team["team_id"]) if cost is None else Spend(int(cost), int(tokens or 0))
        return Usage(bool(allowed), float(wait_ms), spend, int(platform_today or 0), int(version or 0))

    def refuse_if_over(self, team: dict, usage: Usage) -> None:
        """Refuse a key over its request limit or a team with no budget left."""
        if not usage.allowed:
            wait = max(1, -(-int(usage.wait_ms) // 1000))
            raise GatewayError(429, "rate_limit_exceeded", f"This key is limited to {team['rpm']} requests per minute. "
                                                           f"Try again in {wait} seconds.", wait)
        if usage.platform_today >= rupees_to_nano(settings.PLATFORM_DAILY_CAP_INR):
            raise GatewayError(429, "platform_cap_reached", "The platform's daily spending cap is reached.", 3600)
        if self._is_exhausted(team, usage.spend):
            raise self._budget_error(team)

    def _check_rate_locally(self, key_id: int, rpm: int) -> tuple[bool, float]:
        times, now = self.local_requests[key_id], time.monotonic()
        while times and times[0] <= now - 60:
            times.popleft()
        if len(times) >= rpm:
            return False, 60_000
        times.append(now)
        return True, 0

    async def spend_this_month(self, team_id: int) -> Spend:
        cost, tokens = await self.redis.hmget(self._month_key(team_id), "cost", "tokens")
        return await self._restore_month(team_id) if cost is None else Spend(int(cost), int(tokens or 0))

    async def _restore_month(self, team_id: int) -> Spend:
        """Used for a team's first request each month, and if Redis ever loses its data."""
        key = self._month_key(team_id)
        try:
            row = await self.postgres.fetchrow(
                """SELECT COALESCE(SUM(cost_nano), 0)::bigint AS cost, COALESCE(SUM(tokens), 0)::bigint AS tokens
                   FROM usage_daily WHERE team_id = $1 AND day >= date_trunc('month', $2::date)""",
                team_id, india_today())
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.hsetnx(key, "cost", row["cost"])
                pipe.hsetnx(key, "tokens", row["tokens"])
                pipe.expire(key, MONTH_KEY_SECONDS)
                await pipe.execute()
        except (redis.RedisError, asyncpg.PostgresError, OSError):
            log.error("Budget counters unavailable, allowing the request")
            return Spend(0, 0)
        return Spend(row["cost"], row["tokens"])

    @staticmethod
    def _is_exhausted(team: dict, spend: Spend) -> bool:
        over_cost = team["budget_nano"] is not None and spend.cost_nano >= team["budget_nano"]
        over_tokens = team["token_budget"] is not None and spend.tokens >= team["token_budget"]
        return over_cost or over_tokens

    @staticmethod
    def _budget_error(team: dict) -> GatewayError:
        parts = []
        if team["budget_nano"] is not None:
            parts.append(f"₹{nano_to_rupees(team['budget_nano']):g}")
        if team["token_budget"] is not None:
            parts.append(f"{team['token_budget']} tokens")
        message = f"Team '{team['name']}' has used its monthly budget of {' and '.join(parts)}."
        return GatewayError(429, "budget_exceeded", message, 3600)

    async def reserve(self, team: dict, cost_nano: int, tokens: int, request_id: str) -> str | None:
        """Hold money for a call that is about to start. Returns a ticket for settle()."""
        def text(value):
            return "" if value is None else value
        try:
            ticket = await self.reserve_script(
                keys=[self._month_key(team["team_id"]), f"reserved:{team['team_id']}"],
                args=[text(team["budget_nano"]), text(team["token_budget"]), cost_nano, tokens, request_id,
                      RESERVATION_SECONDS])
        except redis.RedisError:
            log.error("Could not reserve budget, allowing the request")
            return None
        if not ticket:
            raise self._budget_error(team)
        return ticket

    async def settle(self, team_id: int, ticket: str | None, spend: Spend) -> None:
        """Replace the estimate with what the provider really counted."""
        day = india_today().isoformat()
        day_key = f"usage:day:{team_id}:{day}"
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                if ticket:
                    pipe.zrem(f"reserved:{team_id}", ticket)
                pipe.hincrby(self._month_key(team_id), "cost", spend.cost_nano)
                pipe.hincrby(self._month_key(team_id), "tokens", spend.tokens)
                pipe.hincrby(day_key, "cost", spend.cost_nano)
                pipe.hincrby(day_key, "tokens", spend.tokens)
                pipe.hincrby(day_key, "requests", 1)
                pipe.expire(day_key, DAY_KEY_SECONDS)
                pipe.sadd("usage:changed", f"{team_id}:{day}")  # the trace worker copies these to Postgres
                pipe.incrby(self._platform_key(), spend.cost_nano)
                pipe.expire(self._platform_key(), DAY_KEY_SECONDS)
                await pipe.execute()
        except redis.RedisError:
            log.error("Could not record usage: team=%s cost_nano=%s tokens=%s", team_id, spend.cost_nano, spend.tokens)

    @staticmethod
    def _month_key(team_id: int) -> str:
        return f"usage:month:{team_id}:{india_now():%Y-%m}"

    @staticmethod
    def _platform_key() -> str:
        return f"usage:platform:{india_today().isoformat()}"
