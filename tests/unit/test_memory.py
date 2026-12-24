"""ChromaMemory's owner filter and deletes, against a fake collection (no Chroma server)."""

from __future__ import annotations

from typing import Any

from athena.config import Settings
from athena.memory import MEMORY_COLLECTION, ChromaMemory


class FakeCollection:
    def __init__(self) -> None:
        self.queries: list[dict[str, Any]] = []
        self.deleted: list[list[str]] = []

    def count(self) -> int:
        return 1

    def query(self, **kwargs: Any) -> dict[str, Any]:
        self.queries.append(kwargs)
        return {"ids": [["run-1"]], "documents": [["Task: x"]], "metadatas": [[{"completed_at": "t"}]],
                "distances": [[0.25]]}

    def delete(self, ids: list[str]) -> None:
        self.deleted.append(ids)


def memory_with(collection: FakeCollection) -> ChromaMemory:
    memory = ChromaMemory(Settings(memory_top_k=3))
    memory._collections[MEMORY_COLLECTION] = collection
    return memory


def test_search_with_an_owner_filters_by_owner():
    collection = FakeCollection()
    results = memory_with(collection).search_memory("checkout", owner="guest:abc")
    assert collection.queries[0]["where"] == {"owner": "guest:abc"}
    assert collection.queries[0]["n_results"] == 3
    assert results[0]["run_id"] == "run-1"


def test_search_without_an_owner_is_unfiltered():
    collection = FakeCollection()
    memory_with(collection).search_memory("checkout")
    assert "where" not in collection.queries[0]


def test_forget_runs_deletes_by_id_and_skips_empty_lists():
    collection = FakeCollection()
    memory = memory_with(collection)
    memory.forget_runs([])
    memory.forget_runs(["a", "b"])
    assert collection.deleted == [["a", "b"]]
