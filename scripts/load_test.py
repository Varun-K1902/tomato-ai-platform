"""Load test: 50 streams at the same time against a fake provider with a known delay.

Overhead is the time the gateway itself adds: total time minus time spent waiting for the provider.
The first requests after a start are slower, so an uncounted warm-up runs first.
Run it inside the test network:  python -m scripts.load_test
"""
import asyncio
import os
import statistics
import time

import aiohttp

BASE_URL = os.getenv("BASE_URL", "http://caddy")
STREAMS = int(os.getenv("STREAMS", "50"))
REQUESTS = int(os.getenv("REQUESTS", "500"))
SPREAD_SECONDS = float(os.getenv("SPREAD_SECONDS", "1.2"))   # 0 starts all 50 in the same instant
SPEED = os.getenv("SPEED", "REALISTIC")   # set to FAST to push the gateway to its limit
ADMIN = {"username": "admin", "password": os.getenv("ADMIN_PASSWORD", "admin-test")}
# A different subject each time, so no scenario benefits from answers or embeddings of the one before
WARM_UP = ("warm-up, not counted", "barley", {"blocked_topics": ["cricket betting"]}, {})
WARM_UP_REQUESTS = 100
SCENARIOS = [
    ("cache off", "rice", {}, {"X-Tomato-Cache": "off"}),
    ("cache on, every question new", "wheat", {}, {}),
    ("cache on + blocked topics", "maize", {"blocked_topics": ["cricket betting"]}, {}),
]


def p(values: list[float], percent: int) -> float:
    return statistics.quantiles(values, n=100)[percent - 1]


async def one_stream(client: aiohttp.ClientSession, headers: dict, question: str) -> float:
    """Read one full stream. Returns the time to the first word in milliseconds."""
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": question}]}
    started, first = time.perf_counter(), None
    last = b""
    async with client.post("/v1/chat/completions", json=body, headers=headers) as reply:
        assert reply.status == 200, await reply.text()
        async for line in reply.content:
            if first is None and b'"content"' in line:
                first = (time.perf_counter() - started) * 1000
            last = line.strip() or last
    assert last == b"data: [DONE]"
    return first


async def get_json(client: aiohttp.ClientSession, path: str, **params):
    async with client.get(path, params=params) as reply:
        return await reply.json()


async def run(client: aiohttp.ClientSession, name: str, subject: str, team: dict, extra_headers: dict,
              requests: int = REQUESTS) -> None:
    async with client.post("/api/eval/team", json=team | {"rpm": 1_000_000, "budget_inr": 1000}) as reply:
        key = (await reply.json())["api_key"]
    headers = {"Authorization": f"Bearer {key}"} | extra_headers
    team_id = max(t["id"] for t in await get_json(client, "/admin/api/teams"))
    slots = asyncio.Semaphore(STREAMS)

    async def limited(number: int) -> float:
        async with slots:
            if number < STREAMS:  # real people do not all click in the same millisecond
                await asyncio.sleep(SPREAD_SECONDS * number / STREAMS)
            return await one_stream(client, headers, f"{SPEED} Tell me fact {number} about {subject}")

    started = time.perf_counter()
    first_words = await asyncio.gather(*(limited(number) for number in range(requests)))
    seconds = time.perf_counter() - started
    totals = {}
    for _ in range(60):  # traces arrive a moment later
        totals = (await get_json(client, "/admin/api/overview", hours=1, team_id=team_id))["totals"]
        if totals["requests"] >= requests:
            break
        await asyncio.sleep(0.5)
    print(f"{name:<30} requests={totals['requests']} errors={totals['errors']} rate={requests / seconds:.0f}/s "
          f"first word p50={p(first_words, 50):.0f}ms p95={p(first_words, 95):.0f}ms "
          f"GATEWAY OVERHEAD p95={totals['overhead_p95_ms']:.1f}ms")


async def main() -> None:
    # unsafe=True lets the login cookie work for a host without a domain name, such as "caddy" or an IP address
    async with aiohttp.ClientSession(BASE_URL, timeout=aiohttp.ClientTimeout(60),
                                     cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
        assert (await client.post("/admin/api/login", json=ADMIN)).status == 200
        print(f"{STREAMS} streams at the same time, {REQUESTS} requests per scenario, starts spread over {SPREAD_SECONDS}s")
        await run(client, *WARM_UP, requests=WARM_UP_REQUESTS)
        for scenario in SCENARIOS:
            await run(client, *scenario)


if __name__ == "__main__":
    asyncio.run(main())
