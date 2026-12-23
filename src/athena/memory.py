"""Long-term semantic memory and the knowledge base, both in ChromaDB.

* ``athena_knowledge``: runbooks from ``knowledge/*.md``, upserted by file name on worker start.
* ``athena_memory``: one document per completed run, upserted with ``id = run_id`` by the ``finalize`` node.

Embeddings are computed locally with Chroma's default all-MiniLM-L6-v2 ONNX model (baked into the image), so
memory works offline and no text leaves the deployment for embedding.
"""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import chromadb
from chromadb.config import Settings as ChromaSettings
from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

from athena.config import Settings
from athena.tools.base import TransientToolError

log = logging.getLogger(__name__)

KNOWLEDGE_COLLECTION = "athena_knowledge"
MEMORY_COLLECTION = "athena_memory"
_EXCERPT_CHARS = 900
# The Chroma HTTP client has no request timeout, so calls run in a worker thread with a deadline.
# A timed-out call can finish in the background; every operation here is a read or an idempotent upsert.
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="chroma")


def _with_timeout[T](fn: Callable[[], T], timeout_s: float, what: str) -> T:
    future = _pool.submit(fn)
    try:
        return future.result(timeout=timeout_s)
    except concurrent.futures.TimeoutError as exc:
        raise TransientToolError(f"ChromaDB {what} timed out after {timeout_s:.0f}s") from exc
    except Exception as exc:  # connection refused, 5xx, ...
        raise TransientToolError(f"ChromaDB {what} failed: {type(exc).__name__}: {exc}") from exc


class ChromaMemory:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._timeout_s = settings.tool_timeout_s
        self._client: Any = None
        self._collections: dict[str, Any] = {}
        self._embedding = DefaultEmbeddingFunction()

    def _collection(self, name: str) -> Any:
        """Call only from inside ``_with_timeout``: the first use makes HTTP requests."""
        if name not in self._collections:
            if self._client is None:
                self._client = chromadb.HttpClient(
                    host=self._settings.chroma_host,
                    port=self._settings.chroma_port,
                    settings=ChromaSettings(anonymized_telemetry=False),
                )
            self._collections[name] = self._client.get_or_create_collection(
                name=name, embedding_function=self._embedding
            )
        return self._collections[name]

    # Knowledge base -------------------------------------------------------------------------------------
    def seed_knowledge(self, directory: Path) -> int:
        docs = sorted(directory.glob("*.md"))
        if not docs:
            return 0
        ids, texts, metas = [], [], []
        for path in docs:
            text = path.read_text(encoding="utf-8")
            title = next((line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("#")), path.stem)
            ids.append(path.stem)
            texts.append(text)
            metas.append({"title": title, "source": f"knowledge/{path.name}"})
        _with_timeout(
            lambda: self._collection(KNOWLEDGE_COLLECTION).upsert(ids=ids, documents=texts, metadatas=metas),
            max(self._timeout_s, 60.0),
            "knowledge seed",
        )
        return len(ids)

    def search_knowledge(self, query: str) -> list[dict[str, Any]]:
        result = _with_timeout(
            lambda: self._collection(KNOWLEDGE_COLLECTION).query(
                query_texts=[query], n_results=self._settings.knowledge_top_k
            ),
            self._timeout_s,
            "knowledge query",
        )
        return [
            {
                "doc_id": doc_id,
                "title": (meta or {}).get("title", doc_id),
                "excerpt": (doc or "")[:_EXCERPT_CHARS],
                "distance": round(float(dist), 4),
            }
            for doc_id, doc, meta, dist in zip(
                result["ids"][0], result["documents"][0], result["metadatas"][0], result["distances"][0], strict=True
            )
        ]

    # Run memory -----------------------------------------------------------------------------------------
    def search_memory(self, query: str) -> list[dict[str, Any]]:
        def query_memory() -> Any:
            collection = self._collection(MEMORY_COLLECTION)
            if collection.count() == 0:
                return None
            return collection.query(query_texts=[query], n_results=self._settings.memory_top_k)

        result = _with_timeout(query_memory, self._timeout_s, "memory query")
        if result is None:
            return []
        return [
            {
                "run_id": run_id,
                "summary": (doc or "")[:_EXCERPT_CHARS],
                "completed_at": (meta or {}).get("completed_at"),
                "distance": round(float(dist), 4),
            }
            for run_id, doc, meta, dist in zip(
                result["ids"][0], result["documents"][0], result["metadatas"][0], result["distances"][0], strict=True
            )
        ]

    def remember_run(self, run_id: str, document: str, metadata: dict[str, Any]) -> None:
        """Upsert keyed by run id: a ``finalize`` step replayed after a crash overwrites, never duplicates."""
        _with_timeout(
            lambda: self._collection(MEMORY_COLLECTION).upsert(ids=[run_id], documents=[document], metadatas=[metadata]),
            self._timeout_s,
            "memory upsert",
        )

    def forget_run(self, run_id: str) -> None:
        _with_timeout(lambda: self._collection(MEMORY_COLLECTION).delete(ids=[run_id]), self._timeout_s, "delete")

    def get_memory(self, run_id: str) -> dict[str, Any] | None:
        result = _with_timeout(
            lambda: self._collection(MEMORY_COLLECTION).get(ids=[run_id]), self._timeout_s, "memory get"
        )
        if not result["ids"]:
            return None
        return {"id": result["ids"][0], "document": result["documents"][0], "metadata": result["metadatas"][0]}

    def heartbeat(self) -> bool:
        try:
            _with_timeout(lambda: self._collection(KNOWLEDGE_COLLECTION), 5.0, "heartbeat")
            return True
        except TransientToolError:
            return False
