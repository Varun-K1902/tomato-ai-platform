"""Semantic cache: reuse an earlier answer when a team asks the same thing in other words.

Similarity alone is not safe. "I am allergic to nuts" and "I am not allergic to nuts" score 0.99.
So similarity only finds a candidate, and the checks in compare_questions() decide whether to serve it.
A miss costs a few paise. A wrong answer costs trust. So every doubt is a miss.
"""
import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import asyncpg
import redis.asyncio as redis

from gateway.embeddings import Embedder

log = logging.getLogger("gateway.cache")
CANDIDATES = 3
# The cache is a saving, not a promise, so a busy gateway gives up on a slow lookup and calls the model.
QUIET_SECONDS = 1.0
BUSY_SECONDS = 0.035
BUSY_AT = 2                 # this many lookups already running means busy
MAX_QUESTION_CHARS = 1000   # the embedding model reads only the start of a long text, so long ones are unsafe
SETTINGS_IN_SCOPE = ("temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed", "response_format",
                     "presence_penalty", "frequency_penalty")

NEGATIONS = set("not no never without non cannot cant dont doesnt didnt isnt arent wasnt wont shouldnt couldnt "
                "wouldnt neither nor except नहीं मत ना न बिना nahi nahin mat bina".split())
NUMBER_WORDS = set("zero one two three four five six seven eight nine ten eleven twelve twenty thirty forty fifty hundred "
                   "thousand lakh crore first second third fourth fifth last half double twice once एक दो तीन चार पांच "
                   "छह सात आठ नौ दस पहला दूसरा तीसरा".split())
# Words that only shape the question and do not change its answer
FILLER = set("a an the is are was were be do does did can could would should will may i me my we our you your it its of "
             "to in on at for from by with and or if that this there what which who whom how when where why tell explain "
             "describe give show please about mean means meaning kindly just some any get want need know let say "
             "क्या है हैं का की के को में से मुझे बताओ बताइए कैसे क्यों".split())
TIME_SENSITIVE = re.compile(
    r"\b(today|tonight|now|current|currently|latest|yesterday|tomorrow|this (week|month|year)|right now|recent|"
    r"live|weather|price of|stock|score|news|aaj|abhi|kal)\b|आज|अभी|कल", re.IGNORECASE)


@dataclass
class CacheHit:
    response: dict
    status: str                 # hit (same words) or semantic_hit (same meaning)
    similarity: float


def is_cacheable(body: dict, has_pii: bool) -> bool:
    last = body["messages"][-1]
    if body.get("tools") or has_pii or last["role"] != "user" or not isinstance(last.get("content"), str):
        return False
    if any(message["role"] == "tool" for message in body["messages"]):
        return False
    question = last["content"]
    return 0 < len(question) <= MAX_QUESTION_CHARS and not TIME_SENSITIVE.search(question)


def scope_hash(body: dict, route: str, prompt: tuple[str | None, int | None]) -> str:
    """Two requests may share an answer only if everything except the last question is identical."""
    # The prompt version is included, so promoting a new version never serves the old version's answers.
    scope = {"route": route, "prompt": prompt, "earlier": body["messages"][:-1],
             "settings": {key: body.get(key) for key in SETTINGS_IN_SCOPE}}
    return hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def words_of(text: str) -> list[str]:
    cleaned = text.lower().replace("'", "").replace("’", "")
    return [word for word in re.split(r"[\s.,!?;:\"()\[\]{}।/\-]+", cleaned) if word]


def _root(word: str) -> str:
    """Treat 'refund' and 'refunds' as the same word."""
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _numbers(words: list[str]) -> list[str]:
    return sorted(word for word in words if word in NUMBER_WORDS or any(letter.isdigit() for letter in word))


def compare_questions(first: str, second: str) -> str:
    """Return 'same', 'different' or 'unsure'."""
    a, b = words_of(first), words_of(second)
    if a == b:
        return "same"
    if _numbers(a) != _numbers(b):
        return "different"      # 5 days is not 50 days, and "first" is not "third"
    if len(NEGATIONS & set(a)) != len(NEGATIONS & set(b)):
        return "different"      # allergic is not "not allergic"
    if sorted(a) == sorted(b):
        return "different"      # "10 USD to INR" is not "10 INR to USD"
    meaning_a, meaning_b = ({_root(w) for w in words if w not in FILLER} for words in (a, b))
    return "same" if meaning_a == meaning_b else "unsure"


class SemanticCache:
    def __init__(self, postgres: asyncpg.Pool, redis_client: redis.Redis, embedder: Embedder):
        self.postgres = postgres
        self.redis = redis_client
        self.embedder = embedder
        self.lookups_running = 0

    async def find(self, team: dict, scope: str, question: str,
                   same_answer: Callable[[str, str], Awaitable[bool]]) -> CacheHit | None:
        """Look for a safe earlier answer. Any failure is just a miss."""
        try:
            exact = await self.redis.get(self._exact_key(team["team_id"], scope, question))
            if exact:
                return CacheHit(json.loads(exact), "hit", 1.0)
            for row in await self._candidates(team, scope, question):
                if row["similarity"] < team["cache_threshold"]:
                    return None
                verdict = compare_questions(question, row["question"])
                if verdict == "same" or (verdict == "unsure" and await same_answer(row["question"], question)):
                    return CacheHit(row["response"], "semantic_hit", round(row["similarity"], 4))
        except TimeoutError:
            log.debug("Cache lookup took too long, treated as a miss")
        except (redis.RedisError, asyncpg.PostgresError, OSError) as error:
            log.warning("Cache lookup skipped: %s", type(error).__name__)
        return None

    async def _candidates(self, team: dict, scope: str, question: str) -> list[asyncpg.Record]:
        """The closest earlier questions. Raises TimeoutError when it takes too long, which counts as a miss."""
        limit = BUSY_SECONDS if self.lookups_running >= BUSY_AT else QUIET_SECONDS
        self.lookups_running += 1
        try:
            async with asyncio.timeout(limit):
                vector = (await self.embedder.embed([question]))[0]
                return await self._nearest(team, scope, vector)
        finally:
            self.lookups_running -= 1

    async def _nearest(self, team: dict, scope: str, vector: list[float]) -> list[asyncpg.Record]:
        # Filtering by team and scope first leaves few rows, so comparing all of them is fast and exact.
        # The inner SELECT around $1 makes Postgres read the vector once. Without it, it was read again for every
        # stored row: 96 ms instead of 1 ms with 1000 rows.
        return await self.postgres.fetch(
            """SELECT question, response, 1 - distance AS similarity FROM (
                   SELECT question, response, embedding <=> (SELECT $1::text::vector) AS distance FROM cache_entries
                   WHERE team_id = $2 AND scope_hash = $3 AND expires_at > now()) AS entries
               ORDER BY distance LIMIT $4""",
            str(vector), team["team_id"], scope, CANDIDATES)

    async def save(self, team: dict, scope: str, question: str, response: dict) -> None:
        seconds = team["cache_ttl_seconds"]
        try:
            await self.redis.set(self._exact_key(team["team_id"], scope, question), json.dumps(response), ex=seconds)
            vector = await self.embedder.embed_for_saving(question)
            if vector is None:
                return
            await self.postgres.execute(
                """INSERT INTO cache_entries (team_id, scope_hash, question, embedding, response, expires_at)
                   VALUES ($1, $2, $3, $4::text::vector, $5, now() + make_interval(secs => $6))""",
                team["team_id"], scope, question, str(vector), response, float(seconds))
        except (redis.RedisError, asyncpg.PostgresError, OSError, TimeoutError) as error:
            log.warning("Cache save skipped: %s", type(error).__name__)

    @staticmethod
    def _exact_key(team_id: int, scope: str, question: str) -> str:
        return f"cache:{team_id}:{hashlib.sha256(f'{scope}:{question.strip()}'.encode()).hexdigest()}"
