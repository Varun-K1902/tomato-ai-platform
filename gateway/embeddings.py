"""Turns text into a list of 384 numbers that captures its meaning. Runs on our own CPU, in English and Hindi."""
import asyncio
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from gateway.load import Load

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
THREADS = 2
LOW_PRIORITY = 5            # Linux: streams get the processor first (0 is normal, 19 is lowest)
REMEMBER = 2000             # recent results, because the topic check, cache lookup and cache save use the same text

# Embeddings are optional work and streams are not. So a busy gateway waits less for them, and starts fewer.
QUIET_SECONDS, BUSY_SECONDS = 1.0, 0.02
QUIET_LIMIT, BUSY_LIMIT = 100, 1


class Embedder:
    def __init__(self, load: Load):
        from fastembed import TextEmbedding  # slow import, only needed by the gateway
        self.load = load
        self.model = TextEmbedding(MODEL_NAME, cache_dir=os.getenv("EMBEDDING_CACHE", "models"), threads=1)
        self.pool = ThreadPoolExecutor(THREADS, "embed", os.nice, (LOW_PRIORITY,))
        self.recent: OrderedDict[str, list[float]] = OrderedDict()
        self.running: dict[str, asyncio.Task] = {}
        self._compute("warm up")

    async def embed_in_time(self, texts: list[str]) -> list[list[float]]:
        """For work a caller is waiting for. Raises TimeoutError when it takes too long."""
        async with asyncio.timeout(BUSY_SECONDS if self.load.is_busy() else QUIET_SECONDS):
            return await self.embed(texts)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Raises TimeoutError when too much is already in progress."""
        return await asyncio.gather(*(self._embed_one(text) for text in texts))

    async def _embed_one(self, text: str) -> list[float]:
        if text in self.recent:
            return self.recent[text]
        if text not in self.running:
            if len(self.running) >= (BUSY_LIMIT if self.load.is_busy() else QUIET_LIMIT):
                raise TimeoutError("no room for another embedding")
            self.running[text] = asyncio.create_task(self._run(text))
        # shield: if this caller stops waiting, the work still finishes, and the cache save can use the result
        return await asyncio.shield(self.running[text])

    async def _run(self, text: str) -> list[float]:
        try:
            vector = await asyncio.get_running_loop().run_in_executor(self.pool, self._compute, text)
            self.recent[text] = vector
            if len(self.recent) > REMEMBER:
                self.recent.popitem(last=False)
            return vector
        finally:
            del self.running[text]

    def _compute(self, text: str) -> list[float]:
        vector = next(iter(self.model.embed([text])))
        return (vector / np.linalg.norm(vector)).tolist()
