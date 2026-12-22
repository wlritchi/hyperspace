"""The search of `GET /search` (see "Search" in the transcript search spec):
title and note matches, then text matches, ranked again with the vectors in
`hybrid` mode."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from embedding import Embedder
from hyperspace_protocol import (
    ReadScope,
    SearchMatch,
    SearchMode,
    SearchResponse,
    SearchResult,
    SessionSummary,
    Snippet,
)
from search import PassageRow, SearchIndex, snippet
from store import SessionKey, Store
from vectors import VectorIndex

log = logging.getLogger(__name__)

# The passages that each ranking reads.
PASSAGE_LIMIT = 200
# The constant of reciprocal rank fusion.
RRF_K = 60
MAX_SNIPPETS = 3
# The characters of the snippet of a semantic match.
SEMANTIC_SNIPPET = 200
# The most sessions that only the vectors find. The vectors rank all
# passages, also those with no relation to the query.
SEMANTIC_ONLY = 10

type Key = tuple[str, str]


@dataclass
class Finder:
    store: Store
    index: SearchIndex
    embedder: Embedder | None = None
    vectors: VectorIndex | None = None
    # True when the vectors can rank (the worker made a pass).
    ready: Callable[[], bool] = lambda: True
    # A passage with a lower similarity to the query is not a semantic
    # match.
    min_similarity: float = 0.0

    def search(
        self,
        account: str,
        host: str,
        scope: ReadScope,
        query: str,
        mode: SearchMode,
        limit: int,
        harness: str | None = None,
    ) -> SearchResponse:
        first = self.store.list_sessions(
            account,
            host,
            scope,
            harness=harness,
            text=query,
            limit=limit,
            projects=True,
        )
        needle = query.lower()
        titled = [
            s for s in first if needle in (s["metadata"].get("title") or "").lower()
        ]
        noted = [s for s in first if s not in titled]
        results: list[SearchResult] = [
            {"session": s, "match": "title", "snippets": []} for s in titled
        ] + [{"session": s, "match": "note", "snippets": []} for s in noted]
        seen: set[Key] = {(s["harness"], s["session_id"]) for s in first}

        text_hits = self.index.text_search(account, query, harness, PASSAGE_LIMIT)
        text_passages = [(h.passage, h.snippet) for h in text_hits]
        semantic: list[tuple[PassageRow, str]] = []
        used_vectors = False
        if (
            mode == "hybrid"
            and self.embedder is not None
            and self.vectors is not None
            and self.ready()
        ):
            semantic = self._semantic(account, query, harness)
            used_vectors = True
        owners = self.store.generation_owners(
            account,
            sorted({p.generation for p, _ in text_passages + semantic}),
        )
        text_rank = _sessions(text_passages, owners)
        semantic_rank = _sessions(semantic, owners)
        if used_vectors:
            fused = _fuse(text_rank, semantic_rank)
            only = [k for k in fused if k not in text_rank][:SEMANTIC_ONLY]
            order = [k for k in fused if k in text_rank or k in only]
        else:
            order = list(text_rank)
        order = [k for k in order if k not in seen][: max(0, limit - len(results))]
        if order:
            found = self.store.list_sessions(
                account,
                host,
                scope,
                sessions=order,
                limit=len(order),
                projects=True,
            )
            by_key: dict[Key, SessionSummary] = {
                (s["harness"], s["session_id"]): s for s in found
            }
            for key in order:
                summary = by_key.get(key)
                if summary is None:
                    # The credential cannot read it.
                    continue
                match: SearchMatch = "text" if key in text_rank else "semantic"
                snippets = text_rank.get(key, []) + semantic_rank.get(key, [])
                results.append(
                    {
                        "session": summary,
                        "match": match,
                        "snippets": snippets[:MAX_SNIPPETS],
                    }
                )
        shown = [
            SessionKey(account, r["session"]["harness"], r["session"]["session_id"])
            for r in results
            if r["snippets"]
        ]
        if shown:
            self.store.audit_reads(shown, host, "search")
        return {"results": results, "semantic": used_vectors}

    def _semantic(
        self, account: str, query: str, harness: str | None
    ) -> list[tuple[PassageRow, str]]:
        assert self.embedder is not None and self.vectors is not None
        vector = self.embedder.embed_query(query)
        hits = self.vectors.search(account, vector, PASSAGE_LIMIT)
        rows = self.index.passages([p for p, _ in hits])
        out: list[tuple[PassageRow, str]] = []
        for passage, similarity in hits:
            if similarity <= self.min_similarity:
                continue
            row = rows.get(passage)
            if row is None or (harness is not None and row.harness != harness):
                continue
            out.append((row, snippet(row.text[:SEMANTIC_SNIPPET], "")))
        return out


def _sessions(
    passages: Sequence[tuple[PassageRow, str]], owners: dict[str, Key]
) -> dict[Key, list[Snippet]]:
    """The sessions of ranked passages, in the order of their best passage,
    with their snippets. A passage whose generation is not in the index (a
    purge) does not count."""
    out: dict[Key, list[Snippet]] = {}
    for passage, text in passages:
        key = owners.get(passage.generation)
        if key is None or key != (passage.harness, passage.session_id):
            continue
        snippets = out.setdefault(key, [])
        if len(snippets) < MAX_SNIPPETS:
            snippets.append({"role": passage.role, "text": text})
    return out


def _fuse(*rankings: dict[Key, list[Snippet]]) -> list[Key]:
    """Reciprocal rank fusion of rankings of sessions."""
    scores: dict[Key, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking):
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank + 1)
    return sorted(scores, key=lambda k: -scores[k])
