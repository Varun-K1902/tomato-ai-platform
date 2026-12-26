"""Turns text into a list of 384 numbers that captures its meaning. Runs on our own CPU, in English and Hindi."""
import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
WORKERS = 2                 # more workers would take CPU away from live streams
BUSY_AT = 2                 # with this many already running, a cache lookup is not worth waiting for
MAX_WAITING = 100
QUICK_SECONDS = float(os.getenv("CACHE_EMBED_SECONDS", "0.15"))


class Embedder:
    def __init__(self) -> None:
        from fastembed import TextEmbedding  # slow import, only needed by the gateway
        self.model = TextEmbedding(MODEL_NAME, cache_dir=os.getenv("EMBEDDING_CACHE", "models"), threads=1)
        self.pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="embed")
        self.waiting = 0
        self._compute(["warm up"])

    def _compute(self, texts: list[str]) -> list[list[float]]:
        vectors = np.array(list(self.model.embed(texts)))
        return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).tolist()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Wait as long as it takes. Used where skipping is not allowed."""
        self.waiting += 1
        try:
            return await asyncio.get_running_loop().run_in_executor(self.pool, self._compute, texts)
        finally:
            self.waiting -= 1

    async def embed_quickly(self, text: str) -> list[float] | None:
        """Return None instead of making the caller wait. Used by the cache, which is allowed to miss."""
        if self.waiting >= BUSY_AT:
            return None
        try:
            async with asyncio.timeout(QUICK_SECONDS):
                return (await self.embed([text]))[0]
        except TimeoutError:
            return None

    def is_overloaded(self) -> bool:
        return self.waiting >= MAX_WAITING
