"""Background LLM work: prompt evals, shadow comparisons and a little demo traffic. All of it goes through the gateway."""
import asyncio
import logging
import re
import time

import asyncpg
import httpx

from db.seed_data import DEMO_TEAMS
from shared import settings
from shared.clock import india_now
from shared.keys import derived_key
from shared.money import rupees_to_nano
from shared.stores import connect_postgres, connect_redis_worker
from workers.queue import finish, read_batches

log = logging.getLogger("worker.evals")
GROUP = "eval-worker"
AT_ONCE = 2                  # slow on purpose, so evals leave room for live traffic
TRIES = 4
WAIT_BETWEEN_TRIES = 15      # free provider limits reset every minute
ANSWER_TOKENS = 200
DEMO_EVERY_HOURS = 3

DEMO_QUESTIONS = [
    ("support-chat", "What should I do if my food arrives cold?"),
    ("support-chat", "How do I add a second delivery address?"),
    ("bulk-summaries", "Summarise in one line: The biryani was tasty but the raita was missing and the rider was polite."),
    ("bulk-summaries", "Suggest three tags for a restaurant that sells wood-fired pizza."),
    ("careful-answers", "Write a one-line push notification for a weekend dosa offer."),
    ("careful-answers", "My phone is 98765 43210. Write a polite reply confirming you will call me."),
]


class Gateway:
    """Calls the gateway like any other team would."""

    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=settings.GATEWAY_URL, timeout=90)

    async def ask(self, key: str, body: dict, only_this_model: bool = False) -> dict:
        headers = {"Authorization": f"Bearer {key}", "X-Tomato-Cache": "off"}
        if only_this_model:
            headers["X-Tomato-No-Fallback"] = "true"
        started = time.perf_counter()
        reply = await self.http.post("/chat/completions", json=body, headers=headers)
        elapsed = round((time.perf_counter() - started) * 1000)
        data = reply.json()
        if reply.status_code != 200:
            raise RuntimeError(f"{reply.status_code} {data['error']['code']}")
        return {"text": data["choices"][0]["message"]["content"] or "", "usage": data["usage"], "ms": elapsed,
                "cost_nano": rupees_to_nano(float(reply.headers["X-Tomato-Cost-INR"]))}

    async def ask_patiently(self, key: str, body: dict) -> dict:
        """Evals can wait, so a busy provider is not a wrong answer."""
        for attempt in range(TRIES):
            try:
                return await self.ask(key, body, only_this_model=True)
            except (RuntimeError, httpx.HTTPError, ValueError, KeyError):
                if attempt == TRIES - 1:
                    raise
                await asyncio.sleep(WAIT_BETWEEN_TRIES)


def is_correct(output: str, expected: str) -> bool:
    """The answer must be the expected label. Extra punctuation and letter case do not matter."""
    def plain(text: str) -> str:
        return re.sub(r"[^\w\s]", "", text).strip().lower()
    return plain(output) == plain(expected)


async def run_eval(postgres: asyncpg.Pool, gateway: Gateway, run_id: int) -> None:
    run = await postgres.fetchrow("UPDATE eval_runs SET status = 'running' WHERE id = $1 RETURNING *", run_id)
    if not run:
        return
    items = await postgres.fetch("SELECT * FROM dataset_items WHERE dataset_name = $1 ORDER BY id", run["dataset_name"])
    done = {tuple(row) for row in await postgres.fetch(
        "SELECT item_id, version, model FROM eval_results WHERE run_id = $1", run_id)}  # after a restart, carry on
    jobs = [(item, version, model) for item in items for version in run["versions"] for model in run["models"]
            if (item["id"], version, model) not in done]
    slots = asyncio.Semaphore(AT_ONCE)

    async def one(item, version: int, model: str) -> None:
        async with slots:
            await answer_one(postgres, gateway, run, item, version, model)

    results = await asyncio.gather(*(one(*job) for job in jobs), return_exceptions=True)
    problems = [str(result) for result in results if isinstance(result, Exception)]
    await postgres.execute("UPDATE eval_runs SET status = $2, finished_at = now(), error = $3 WHERE id = $1",
                           run_id, "failed" if problems else "done", problems[0] if problems else None)


async def answer_one(postgres: asyncpg.Pool, gateway: Gateway, run, item, version: int, model: str) -> None:
    prompt = {"name": run["prompt_name"], "version": version, "variables": item["variables"]}
    body = {"model": model, "prompt": prompt, "temperature": 0, "max_tokens": ANSWER_TOKENS}
    row = {"output": None, "correct": False, "ms": None, "cost": 0, "in": 0, "out": 0, "error": None}
    try:
        reply = await gateway.ask_patiently(settings.EVAL_TEAM_KEY, body)
        row |= {"output": reply["text"], "correct": is_correct(reply["text"], item["expected"]), "ms": reply["ms"],
                "cost": reply["cost_nano"], "in": reply["usage"]["prompt_tokens"],
                "out": reply["usage"]["completion_tokens"]}
    except (RuntimeError, httpx.HTTPError, ValueError, KeyError) as error:
        row["error"] = str(error) or type(error).__name__
    await postgres.execute(
        "INSERT INTO eval_results VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) ON CONFLICT DO NOTHING",
        run["id"], item["id"], version, model, row["output"], row["correct"], row["ms"], row["cost"], row["in"],
        row["out"], row["error"])


async def run_shadow(postgres: asyncpg.Pool, gateway: Gateway, job: dict) -> None:
    """Ask the candidate model the same thing, then ask a judge if both answers agree."""
    candidate, agree, problem = {"text": None, "ms": None, "cost_nano": None}, None, None
    try:
        body = {"model": job["candidate_model"], "messages": job["messages"]}
        candidate = await gateway.ask(settings.EVAL_TEAM_KEY, body, only_this_model=True)
        question = ("Do these two answers tell the user the same thing? Reply YES or NO.\n\n"
                    f"Answer 1: {job['primary_text']}\n\nAnswer 2: {candidate['text']}")
        verdict = await gateway.ask(settings.EVAL_TEAM_KEY,
                                    {"model": "auto", "max_tokens": 32, "messages": [{"role": "user", "content": question}]})
        agree = verdict["text"].strip().lower().startswith("yes")
    except (RuntimeError, httpx.HTTPError, ValueError, KeyError) as error:
        problem = str(error) or type(error).__name__
    await postgres.execute(
        """INSERT INTO shadow_results (trace_id, route, primary_model, candidate_model, primary_ms, candidate_ms,
               primary_cost_nano, candidate_cost_nano, agree, primary_text, candidate_text, error)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12) ON CONFLICT DO NOTHING""",
        job["trace_id"], job["route"], job["primary_model"], job["candidate_model"], job["primary_ms"], candidate["ms"],
        job["primary_cost_nano"], candidate["cost_nano"], agree, job["primary_text"], candidate["text"], problem)


async def demo_traffic_forever(gateway: Gateway, client) -> None:
    """A few real questions from clearly named demo teams, so the dashboard always has fresh data."""
    while True:
        slot = f"demo:{india_now():%Y-%m-%d}:{india_now().hour // DEMO_EVERY_HOURS}"
        if await client.set(slot, 1, nx=True, ex=2 * 86400):
            for number, (route, question) in enumerate(DEMO_QUESTIONS):
                team = DEMO_TEAMS[number % len(DEMO_TEAMS)][0]
                body = {"model": route, "max_tokens": 120, "messages": [{"role": "user", "content": question}]}
                try:
                    await gateway.ask(derived_key(team), body)
                except (RuntimeError, httpx.HTTPError, ValueError, KeyError) as error:
                    log.warning("Demo question failed: %s", error)
        await asyncio.sleep(600)


async def main() -> None:
    postgres, client, gateway = await connect_postgres(max_size=4), connect_redis_worker(), Gateway()
    demo = asyncio.create_task(demo_traffic_forever(gateway, client))
    async for stream, messages in read_batches(client, ["evals", "shadow"], GROUP):
        for message_id, job in messages:
            if stream == "evals":
                await run_eval(postgres, gateway, job["run_id"])
            else:
                await run_shadow(postgres, gateway, job)
            await finish(client, stream, GROUP, [message_id])
        if demo.done():
            demo.result()  # raises, so Docker restarts us instead of demo traffic silently stopping


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
