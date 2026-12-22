"""The vector index of the semantic search (see "Vector index" in the
transcript search spec).

The first implementation is a brute-force search in memory, over the
vectors in `search.sqlite3`. A vector database can implement the same
interface later. A caller drops the hits of passages that do not exist any
more, so an implementation can remove deleted vectors late.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from embedding import Vectors
from search import SearchIndex


class VectorIndex(Protocol):
    def search(
        self, account: str, query: Vectors, limit: int
    ) -> list[tuple[int, float]]:
        """The passages of `account` nearest to `query` (one row), as
        (passage id, similarity), best first. A passage shows once."""
        ...


@dataclass
class _Matrix:
    passages: list[int] = field(default_factory=list[int])
    rows: list[Vectors] = field(default_factory=list[Vectors])
    matrix: Vectors | None = None
    last_id: int = 0


class MemoryVectorIndex:
    """The vectors of one model, from the search data, in one matrix for
    each account. The matrix loads on the first search of the account, then
    loads only the new rows, and loads again after a deletion."""

    def __init__(self, index: SearchIndex, model: str) -> None:
        self.index = index
        self.model = model
        self._lock = threading.Lock()
        self._accounts: dict[str, _Matrix] = {}
        self._deletions = -1

    def search(
        self, account: str, query: Vectors, limit: int
    ) -> list[tuple[int, float]]:
        with self._lock:
            m = self._refresh(account)
            matrix = m.matrix
            passages = m.passages
        if matrix is None or not passages:
            return []
        scores = matrix @ query.reshape(-1)
        # More rows than `limit`, because the chunks of one passage can be
        # near each other.
        take = min(len(scores), limit * 4)
        top = np.argpartition(-scores, take - 1)[:take]
        top = top[np.argsort(-scores[top])]
        out: list[tuple[int, float]] = []
        seen: set[int] = set()
        for i in top:
            passage = passages[int(i)]
            if passage in seen:
                continue
            seen.add(passage)
            out.append((passage, float(scores[i])))
            if len(out) >= limit:
                break
        return out

    def _refresh(self, account: str) -> _Matrix:
        deletions = self.index.deletions()
        if deletions != self._deletions:
            self._accounts.clear()
            self._deletions = deletions
        m = self._accounts.setdefault(account, _Matrix())
        new = self.index.vectors(self.model, account, m.last_id)
        if new:
            for vid, passage, blob in new:
                m.passages.append(passage)
                m.rows.append(np.frombuffer(blob, dtype="<f4"))
                m.last_id = vid
            dims = {len(r) for r in m.rows}
            if len(dims) == 1:
                m.matrix = np.vstack(m.rows).astype(np.float32)
        return m
