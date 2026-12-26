"""Turns text into a list of 384 numbers that captures its meaning. Runs on our own CPU, in English and Hindi."""
import asyncio
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
QUICK_THREADS = 2           # for work a caller is waiting for
MAX_SAVES_WAITING = 100
REMEMBER = 2000             # recent results, because the topic check, cache lookup and cache save use the same text


class Embedder:
    def __init__(self) -> None:
        from fastembed import TextEmbedding  # slow import, only needed by the gateway
        self.model = TextEmbedding(MODEL_NAME, cache_dir=os.getenv("EMBEDDING_CACHE", "models"), threads=1)
        self.quick_pool = ThreadPoolExecutor(QUICK_THREADS, thread_name_prefix="embed")
        self.save_pool = ThreadPoolExecutor(1, thread_name_prefix="embed-save")  # saves never delay a lookup
        self.saves_waiting = 0
        self.recent: OrderedDict[str, list[float]] = OrderedDict()
        self._compute(["warm up"])

    def _compute(self, texts: list[str]) -> list[list[float]]:
        vectors = np.array(list(self.model.embed(texts)))
        return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).tolist()

    async def _embed_with(self, pool: ThreadPoolExecutor, texts: list[str]) -> list[list[float]]:
        found = {text: self.recent[text] for text in texts if text in self.recent}
        missing = [text for text in texts if text not in found]
        if missing:
            vectors = await asyncio.get_running_loop().run_in_executor(pool, self._compute, missing)
            found |= dict(zip(missing, vectors))
            self.recent |= dict(zip(missing, vectors))
            while len(self.recent) > REMEMBER:
                self.recent.popitem(last=False)
        return [found[text] for text in texts]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """For work a caller is waiting for: the topic check and the cache lookup."""
        return await self._embed_with(self.quick_pool, texts)

    async def embed_for_saving(self, text: str) -> list[float] | None:
        """Runs after the caller has their answer. Returns None if far too much is waiting."""
        if self.saves_waiting >= MAX_SAVES_WAITING:
            return None
        self.saves_waiting += 1
        try:
            return (await self._embed_with(self.save_pool, [text]))[0]
        finally:
            self.saves_waiting -= 1
