"""Circuit breaker: stop calling a provider that keeps failing.

closed    -> calls allowed. Opens when, in 30 seconds, 5 calls failed and they are at least half of all calls,
             or when 10 calls in a row failed. The second rule reacts fast when a busy provider suddenly dies.
open      -> calls skipped for 20 seconds.
half_open -> one test call allowed. Success closes the breaker. Failure opens it for twice as long.

The state lives in Redis, so every gateway process agrees.
"""
import logging

import redis.asyncio as redis

log = logging.getLogger("gateway.breaker")

WINDOW_MS = 30_000
MIN_FAILURES = 5
FAILURE_SHARE = 0.5
FAILURES_IN_A_ROW = 10
FIRST_WAIT_MS = 20_000
LONGEST_WAIT_MS = 300_000
PROBE_MS = 30_000   # if the process making the test call dies, another may try after this

ALLOW_SCRIPT = """
local t = redis.call('TIME'); local now = t[1] * 1000 + math.floor(t[2] / 1000)
local state = redis.call('HGET', KEYS[1], 'state')
if not state or state == 'closed' then return 1 end
if now < tonumber(redis.call('HGET', KEYS[1], 'until')) then return 0 end
redis.call('HSET', KEYS[1], 'state', 'half_open', 'until', now + tonumber(ARGV[1]))
return 1
"""

RECORD_SCRIPT = """
local t = redis.call('TIME'); local now = t[1] * 1000 + math.floor(t[2] / 1000)
local success = ARGV[1] == '1'
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
redis.call('PEXPIRE', KEYS[1], 3600000)
if state == 'half_open' then
  if success then
    redis.call('DEL', KEYS[1])
    return 'closed'
  end
  local wait = math.min(tonumber(redis.call('HGET', KEYS[1], 'wait')) * 2, tonumber(ARGV[6]))
  redis.call('HSET', KEYS[1], 'state', 'open', 'wait', wait, 'until', now + wait)
  return 'open'
end
if state == 'open' then return 'open' end
local started = tonumber(redis.call('HGET', KEYS[1], 'started') or 0)
if now - started > tonumber(ARGV[2]) then
  redis.call('HSET', KEYS[1], 'state', 'closed', 'started', now, 'ok', 0, 'failed', 0)
end
redis.call('HINCRBY', KEYS[1], success and 'ok' or 'failed', 1)
if success then redis.call('HSET', KEYS[1], 'streak', 0) else redis.call('HINCRBY', KEYS[1], 'streak', 1) end
local streak = tonumber(redis.call('HGET', KEYS[1], 'streak'))
local ok = tonumber(redis.call('HGET', KEYS[1], 'ok'))
local failed = tonumber(redis.call('HGET', KEYS[1], 'failed'))
local mostly_failing = failed >= tonumber(ARGV[3]) and failed / (ok + failed) >= tonumber(ARGV[4])
if mostly_failing or streak >= tonumber(ARGV[7]) then
  redis.call('HSET', KEYS[1], 'state', 'open', 'wait', ARGV[5], 'until', now + tonumber(ARGV[5]))
  return 'open'
end
return 'closed'
"""


class CircuitBreaker:
    def __init__(self, redis_client: redis.Redis):
        self.allow_script = redis_client.register_script(ALLOW_SCRIPT)
        self.record_script = redis_client.register_script(RECORD_SCRIPT)

    @staticmethod
    def key(provider: str, chaos_team: int | None) -> str:
        """Chaos tests get their own breaker, so one team's test cannot switch a provider off for everyone."""
        scope = f"chaos:{chaos_team}" if chaos_team else "live"
        return f"breaker:{scope}:{provider}"

    async def allows(self, key: str) -> bool:
        try:
            return bool(await self.allow_script(keys=[key], args=[PROBE_MS]))
        except redis.RedisError:
            return True  # without shared state, trying the provider is the safer choice

    async def record(self, key: str, success: bool) -> None:
        args = [int(success), WINDOW_MS, MIN_FAILURES, FAILURE_SHARE, FIRST_WAIT_MS, LONGEST_WAIT_MS,
                FAILURES_IN_A_ROW]
        try:
            state = await self.record_script(keys=[key], args=args)
        except redis.RedisError:
            return
        if state == "open" and not success:
            log.warning("Breaker is open: %s", key)
