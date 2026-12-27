"""Chooses which models to try, in what order, and moves to the next one when a provider fails."""
import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal

import redis.asyncio as redis

from gateway.background import Background
from gateway.breaker import CircuitBreaker
from gateway.errors import GatewayError, ProviderError
from gateway.providers import ProviderClient, wanted_tokens
from gateway.record import RequestRecord
from shared.money import token_cost_nano

log = logging.getLogger("gateway.router")
TRIES_PER_PROVIDER = 2
FIRST_BACKOFF_SECONDS = 0.3
LONGEST_RETRY_AFTER = 1.0     # if a provider asks for a longer wait, another provider is faster
WHOLE_REQUEST_SECONDS = 60
FIRST_CHUNK_SECONDS = 10      # 99 of 100 first words arrive within 1.5 seconds
NEARLY_FULL = 0.9             # leave a provider when 90% of its own limit is used
SMOOTHING = 0.2               # how much one new measurement moves the average latency
LATENCY_SECONDS = 600
ESTIMATED_CHARS_PER_TOKEN = 3


class Router:
    def __init__(self, client: ProviderClient, breaker: CircuitBreaker, redis_client: redis.Redis,
                 background: Background):
        self.client = client
        self.background = background
        self.breaker = breaker
        self.redis = redis_client

    async def candidates(self, models: dict[str, dict], policy: str, named: str | None, timing: str) -> list[dict]:
        """All usable models, best first. A model the caller named goes to the front. For timing see timing_of()."""
        usable = [model for model in models.values() if model["provider"] in self.client.providers]
        if not usable:
            return []
        latency, busy = await self._live_signals(usable, timing)
        order = {
            "cheapest": lambda m: Decimal(m["input_usd"]) + Decimal(m["output_usd"]),
            "fastest": lambda m: latency.get(m["name"], m["typical_latency_ms"]),
            "best_quality": lambda m: -m["quality"],
        }[policy]
        return sorted(usable, key=lambda m: (m["name"] != named, m["provider"] in busy, order(m)))

    async def _live_signals(self, models: list[dict], timing: str) -> tuple[dict[str, float], set[str]]:
        providers = sorted({model["provider"] for model in models})
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                pipe.mget([self._latency_key(model["name"], timing) for model in models])
                for provider in providers:
                    pipe.get(self._minute_key(provider))
                latency, *counts = await pipe.execute()
        except redis.RedisError:
            return {}, set()
        busy = {name for name, count in zip(providers, counts)
                if int(count or 0) >= self.client.providers[name].requests_per_minute * NEARLY_FULL}
        return {model["name"]: float(value) for model, value in zip(models, latency) if value}, busy

    async def complete(self, candidates: list[dict], body: dict, record: RequestRecord, purpose="answer"):
        """Get one full reply. Returns (model, reply)."""
        model, reply = await self._first_success(candidates, record, purpose,
                                                 lambda m: self.client.complete(m, body), stream=False)
        record.add_usage(reply["usage"], cost_of(model, reply["usage"]))
        return model, reply

    async def open_stream(self, candidates: list[dict], body: dict, record: RequestRecord):
        """Start a stream. Returns (model, first chunks, remaining chunks).

        We wait for the first real text before answering the caller, because after that we cannot switch models.
        """
        async def start(model: dict):
            chunks = self.client.stream(model, body)
            try:
                async with asyncio.timeout(FIRST_CHUNK_SECONDS):
                    return await self._read_until_text(chunks), chunks
            except TimeoutError as error:
                await chunks.aclose()  # stop paying for a reply nobody will read
                raise ProviderError(504, "no text in time", timed_out=True) from error

        model, (first, rest) = await self._first_success(candidates, record, "answer", start, stream=True)
        return model, first, self._measured(rest, record)

    @staticmethod
    async def _read_until_text(chunks: AsyncIterator[dict]) -> list[dict]:
        seen = []
        async for chunk in chunks:
            seen.append(chunk)
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content") or delta.get("tool_calls"):
                    return seen
        raise ProviderError(502, "empty reply", provider_is_healthy=True)

    @staticmethod
    async def _measured(chunks: AsyncIterator[dict], record: RequestRecord) -> AsyncIterator[dict]:
        """Count time spent waiting for the provider, so it is not counted as our own overhead."""
        try:
            while True:
                started = time.perf_counter()
                try:
                    chunk = await anext(chunks)
                except StopAsyncIteration:
                    return
                finally:
                    record.provider_ms += (time.perf_counter() - started) * 1000
                yield chunk
        finally:
            await chunks.aclose()

    async def _first_success(self, candidates: list[dict], record: RequestRecord, purpose: str,
                             action: Callable[[dict], Awaitable], stream: bool):
        failed, errors = set(), []
        for model in candidates:
            provider = model["provider"]
            if provider in failed:
                continue
            chaos = provider in record.chaos_providers
            breaker_key = self.breaker.key(provider, record.team["team_id"] if chaos else None)
            if not await self.breaker.allows(breaker_key):
                record.attempts.append({"provider": provider, "model": model["name"], "purpose": purpose,
                                        "result": "skipped, breaker open", "ms": 0})
                failed.add(provider)
                continue
            for attempt in range(TRIES_PER_PROVIDER):
                if record.elapsed_ms() > WHOLE_REQUEST_SECONDS * 1000:
                    raise GatewayError(504, "timeout", "No provider answered in time.")
                try:
                    result, elapsed = await self._try_once(model, record, purpose, action, chaos)
                except ProviderError as error:
                    errors.append(error)
                    if not (error.is_callers_mistake or error.provider_is_healthy):
                        await self.breaker.record(breaker_key, success=False)
                    if attempt + 1 < TRIES_PER_PROVIDER and self._worth_retrying(error):
                        await self._back_off(attempt, record)
                        continue
                    failed.add(provider)
                    break
                # The caller does not have to wait while we write these notes down.
                self.background.run(self.breaker.record(breaker_key, success=True))
                self.background.run(self._remember_latency(model["name"], elapsed, timing_of(purpose, stream)))
                if purpose == "answer":
                    record.provider, record.model = provider, model["name"]
                    record.fallback = record.fallback or bool(failed)
                return model, result
        raise self._all_failed(errors)

    async def report_broken_stream(self, provider: str) -> None:
        """The first word counted as a success, so a stream that breaks later must be counted separately."""
        await self.breaker.record(self.breaker.key(provider, None), success=False)

    async def _try_once(self, model: dict, record: RequestRecord, purpose: str, action, chaos: bool):
        started, outcome = time.perf_counter(), "stopped before it answered"
        try:
            if chaos:
                raise ProviderError(503, "failure requested by the X-Tomato-Chaos header")
            self.background.run(self._count_request(model["provider"]))
            result = await action(model)
            outcome = "ok"
            return result, (time.perf_counter() - started) * 1000
        except ProviderError as error:
            outcome = f"{error.status} {error.message[:120]}"
            log.warning("provider=%s model=%s status=%s trace=%s", model["provider"], model["name"], error.status,
                        record.trace_id)
            raise
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            record.provider_ms += elapsed
            record.attempts.append({"provider": model["provider"], "model": model["name"], "purpose": purpose,
                                    "result": outcome, "ms": round(elapsed)})

    @staticmethod
    def _worth_retrying(error: ProviderError) -> bool:
        if error.timed_out or (error.retry_after or 0) > LONGEST_RETRY_AFTER:
            return False
        return error.status == 429 or error.status >= 500

    @staticmethod
    async def _back_off(attempt: int, record: RequestRecord) -> None:
        # A random wait stops many requests from retrying at the same moment.
        delay = random.uniform(0, FIRST_BACKOFF_SECONDS * 2 ** attempt)
        record.provider_ms += delay * 1000
        await asyncio.sleep(delay)

    @staticmethod
    def _all_failed(errors: list[ProviderError]) -> GatewayError:
        if errors and all(error.is_callers_mistake for error in errors):
            return GatewayError(400, "invalid_request", f"Every provider refused this request: {errors[-1].message}")
        return GatewayError(503, "all_providers_failed", "All providers failed or are switched off. Try again shortly.")

    async def _count_request(self, provider: str) -> None:
        key = self._minute_key(provider)
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                pipe.incr(key)
                pipe.expire(key, 120)
                await pipe.execute()
        except redis.RedisError:
            pass  # only used to avoid busy providers, so losing one count is harmless

    async def _remember_latency(self, model_name: str, sample_ms: float, timing: str) -> None:
        key = self._latency_key(model_name, timing)
        try:
            old = await self.redis.get(key)
            average = sample_ms if old is None else float(old) * (1 - SMOOTHING) + sample_ms * SMOOTHING
            # It expires, or a model with one slow answer would get no traffic and so no chance to improve.
            await self.redis.set(key, round(average, 1), ex=LATENCY_SECONDS)
        except redis.RedisError:
            pass  # routing falls back to the typical latency in the models table

    @staticmethod
    def _latency_key(model_name: str, timing: str) -> str:
        return f"latency:{timing}:{model_name}"

    @staticmethod
    def _minute_key(provider: str) -> str:
        return f"provider:rpm:{provider}:{int(time.time() // 60)}"


def timing_of(purpose: str, stream: bool) -> str:
    """What we measured. Kept apart, because a model that is quick with one word may be slow with a long answer."""
    if purpose == "check":
        return "check"
    return "first_token" if stream else "full_reply"


def cost_of(model: dict, usage: dict) -> int:
    return token_cost_nano(usage["prompt_tokens"], usage["completion_tokens"], model["input_usd"], model["output_usd"])


def estimate_cost(model: dict, body: dict) -> tuple[int, int]:
    """Worst case for one call: (cost, tokens). Used to reserve budget before we know the real numbers."""
    prompt = len(str(body["messages"])) // ESTIMATED_CHARS_PER_TOKEN + 1
    completion = wanted_tokens(body)
    return token_cost_nano(prompt, completion, model["input_usd"], model["output_usd"]), prompt + completion
