"""The search data of the server: the passages that clients extract from
logs, their full-text index, and their vectors (see the transcript search
spec).

The data is in its own SQLite file, `search.sqlite3`. It is derived data:
the index (`index.sqlite3`) is the source of truth for which generations
exist. This module does not know the index. Its caller maps generations to
sessions, and deletes the rows of purged generations.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from hyperspace_protocol import (
    SNIPPET_END,
    SNIPPET_START,
    CoveredPart,
    Passage,
    PassageRole,
    TextCoverage,
    TextUpload,
)

log = logging.getLogger(__name__)

SEARCH_FILE = "search.sqlite3"
_BUSY_TIMEOUT_MS = 10000
# The roles whose passages get vectors. The words of a tool call are names
# and paths, which the text index finds better.
EMBEDDED_ROLES: tuple[PassageRole, ...] = ("user", "agent")
# The characters of a snippet before and after the match.
_SNIPPET_BEFORE = 40
_SNIPPET_AFTER = 160
_SPACE = re.compile(r"\s+")

# Each entry is a list of statements, so that a statement can contain `;`.
_MIGRATIONS: list[list[str]] = [
    [
        """
        CREATE TABLE coverage (
            generation TEXT PRIMARY KEY,
            account TEXT NOT NULL,
            harness TEXT NOT NULL,
            session_id TEXT NOT NULL,
            extractor TEXT NOT NULL,
            "end" INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE passages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            generation TEXT NOT NULL,
            account TEXT NOT NULL,
            harness TEXT NOT NULL,
            session_id TEXT NOT NULL,
            start INTEGER NOT NULL,
            "end" INTEGER NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL
        )
        """,
        "CREATE INDEX passages_generation ON passages (generation)",
        """
        CREATE VIRTUAL TABLE passages_fts USING fts5 (
            text, content = 'passages', content_rowid = 'id',
            tokenize = 'trigram'
        )
        """,
        # One row for each chunk of a passage and each model. `id` is the
        # order of the writes, so that a cache can load only the new rows.
        """
        CREATE TABLE vectors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            passage INTEGER NOT NULL,
            chunk INTEGER NOT NULL,
            model TEXT NOT NULL,
            account TEXT NOT NULL,
            vector BLOB NOT NULL
        )
        """,
        "CREATE INDEX vectors_passage ON vectors (passage)",
        "CREATE INDEX vectors_model ON vectors (model, account, id)",
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ],
    # A passage read takes the passages of a generation by `start`, from the
    # end.
    [
        "CREATE INDEX passages_range ON passages (generation, start)",
        "DROP INDEX passages_generation",
    ],
]


class TextGap(Exception):
    """An upload does not start at the coverage end. The client continues
    from `end`."""

    def __init__(self, end: int) -> None:
        super().__init__(f"the text of this generation is covered up to {end}")
        self.end = end


class BadRange(Exception):
    """An upload goes past the end of the generation."""


@dataclass(frozen=True)
class Owner:
    """The session of a generation."""

    account: str
    harness: str
    session_id: str


@dataclass(frozen=True)
class PassageRow:
    id: int
    generation: str
    harness: str
    session_id: str
    role: PassageRole
    text: str


@dataclass(frozen=True)
class TextPart:
    """The part of a passage read in one generation: the passages that start
    in `[start, end)` and, if `cap` is set, end at or before `cap`."""

    generation: str
    start: int
    end: int
    cap: int | None


@dataclass(frozen=True)
class PassageRead:
    """The answer to a passage read. `start` is the start of the range that
    the answer covers in full."""

    start: int
    covered: list[CoveredPart]
    passages: list[Passage]


@dataclass(frozen=True)
class TextHit:
    """A passage that has the query. A lower `rank` is better."""

    passage: PassageRow
    rank: float
    snippet: str


class SearchIndex:
    """The search data in `path`. One writer connection under a lock, and one
    read connection for each thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._local = threading.local()
        self._writer = self._connect()
        self._writer.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        # The data is derived: a lost commit at a power failure costs only a
        # new upload.
        db.execute("PRAGMA synchronous = NORMAL")
        return db

    def _migrate(self) -> None:
        db = self._writer
        db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
        row = db.execute("SELECT version FROM schema_version").fetchone()
        version = row[0] if row is not None else 0
        if version == len(_MIGRATIONS):
            return
        # A migration can read all passages, which on slow storage takes
        # minutes. These lines tell an operator why.
        log.info(
            "migrating the search data from version %d to %d",
            version,
            len(_MIGRATIONS),
        )
        start = time.monotonic()
        for i in range(version, len(_MIGRATIONS)):
            db.execute("BEGIN IMMEDIATE")
            try:
                for statement in _MIGRATIONS[i]:
                    db.execute(statement)
                db.execute("DELETE FROM schema_version")
                db.execute("INSERT INTO schema_version VALUES (?)", (i + 1,))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        log.info("migrated the search data in %.3fs", time.monotonic() - start)

    def checkpoint(self) -> bool:
        """Empty the WAL file. Return False if a reader or a writer blocked
        it."""
        with self._lock:
            row = self._writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return row[0] == 0

    @contextmanager
    def _write(self) -> Generator[sqlite3.Connection]:
        with self._lock:
            db = self._writer
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    @contextmanager
    def _read(self) -> Generator[sqlite3.Connection]:
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        if db is None:
            db = self._connect()
            db.execute("PRAGMA query_only = ON")
            self._local.db = db
        db.execute("BEGIN")
        try:
            yield db
        finally:
            db.execute("COMMIT")

    # --- Coverage and passages ----------------------------------------------

    def coverage(self, generations: Iterable[str]) -> dict[str, TextCoverage]:
        ids = list(generations)
        with self._read() as db:
            rows = db.execute(
                'SELECT generation, extractor, "end" FROM coverage '
                "WHERE generation IN (SELECT value FROM json_each(?))",
                (_json_list(ids),),
            ).fetchall()
        return {
            r["generation"]: {"extractor": r["extractor"], "end": r["end"]}
            for r in rows
        }

    def put_text(
        self,
        owner: Owner,
        generation: str,
        fork_offset: int,
        length: int,
        upload: TextUpload,
    ) -> TextCoverage:
        """Add the passages of an upload, with the rules of "HTTP API" in the
        spec. Return the new coverage. Raise `TextGap` or `BadRange`."""
        if upload["end"] > length:
            raise BadRange(f"end {upload['end']} is past the generation end {length}")
        extractor = upload["extractor"]
        with self._write() as db:
            row = db.execute(
                'SELECT extractor, "end" FROM coverage WHERE generation = ?',
                (generation,),
            ).fetchone()
            if row is not None and row["extractor"] == extractor:
                current: int = row["end"]
                if upload["end"] <= current:
                    return {"extractor": extractor, "end": current}
                if upload["start"] != current:
                    raise TextGap(current)
            else:
                if upload["start"] != fork_offset:
                    raise TextGap(fork_offset)
                if row is not None:
                    self._delete_passages(db, [generation])
            for p in upload["passages"]:
                cursor = db.execute(
                    "INSERT INTO passages (generation, account, harness, "
                    'session_id, start, "end", role, text) '
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        generation,
                        owner.account,
                        owner.harness,
                        owner.session_id,
                        p["start"],
                        p["end"],
                        p["role"],
                        p["text"],
                    ),
                )
                db.execute(
                    "INSERT INTO passages_fts (rowid, text) VALUES (?, ?)",
                    (cursor.lastrowid, p["text"]),
                )
            db.execute(
                "INSERT INTO coverage (generation, account, harness, session_id, "
                'extractor, "end") VALUES (?, ?, ?, ?, ?, ?) '
                "ON CONFLICT (generation) DO UPDATE SET "
                'extractor = excluded.extractor, "end" = excluded."end"',
                (
                    generation,
                    owner.account,
                    owner.harness,
                    owner.session_id,
                    extractor,
                    upload["end"],
                ),
            )
        return {"extractor": extractor, "end": upload["end"]}

    def _delete_passages(self, db: sqlite3.Connection, generations: list[str]) -> int:
        """Delete the passages and vectors of `generations`, not their
        coverage. Return the number of passages."""
        rows = db.execute(
            "SELECT id, text FROM passages "
            "WHERE generation IN (SELECT value FROM json_each(?))",
            (_json_list(generations),),
        ).fetchall()
        for r in rows:
            # An external-content FTS5 table needs the old text to delete.
            db.execute(
                "INSERT INTO passages_fts (passages_fts, rowid, text) "
                "VALUES ('delete', ?, ?)",
                (r["id"], r["text"]),
            )
        ids = _json_list([r["id"] for r in rows])
        db.execute(
            "DELETE FROM vectors WHERE passage IN (SELECT value FROM json_each(?))",
            (ids,),
        )
        db.execute(
            "DELETE FROM passages WHERE id IN (SELECT value FROM json_each(?))", (ids,)
        )
        if rows:
            db.execute(
                "INSERT INTO meta (key, value) VALUES ('deletions', '1') "
                "ON CONFLICT (key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
            )
        return len(rows)

    def delete_generations(self, generations: Sequence[str]) -> int:
        """Delete all search data of `generations`. Return the number of
        passages."""
        if not generations:
            return 0
        with self._write() as db:
            count = self._delete_passages(db, list(generations))
            db.execute(
                "DELETE FROM coverage WHERE generation IN "
                "(SELECT value FROM json_each(?))",
                (_json_list(list(generations)),),
            )
        return count

    def generations(self) -> set[str]:
        """The generations that have search data."""
        with self._read() as db:
            rows = db.execute(
                "SELECT generation FROM coverage UNION SELECT generation FROM passages"
            ).fetchall()
        return {r[0] for r in rows}

    def deletions(self) -> int:
        """A counter that changes when passages are deleted."""
        with self._read() as db:
            row = db.execute(
                "SELECT value FROM meta WHERE key = 'deletions'"
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def passages(self, ids: Sequence[int]) -> dict[int, PassageRow]:
        with self._read() as db:
            rows = db.execute(
                "SELECT id, generation, harness, session_id, role, text "
                "FROM passages WHERE id IN (SELECT value FROM json_each(?))",
                (_json_list(list(ids)),),
            ).fetchall()
        return {r["id"]: _passage(r) for r in rows}

    def read_passages(
        self, parts: Sequence[TextPart], start: int, limit: int, budget: int
    ) -> PassageRead:
        """The passages of `parts`, with the rules of "Passage read" in the
        spec. `parts` are in the order from the end of the range to its
        `start`. If the answer has more than `limit` passages or `budget`
        bytes of text, keep the passages nearest to the end, and never
        separate the passages of one record."""
        kept: list[Passage] = []  # From the end.
        size = 0
        cut = False

        def keep(group: list[Passage], group_size: int) -> bool:
            nonlocal size
            if kept and (len(kept) + len(group) > limit or size + group_size > budget):
                return False
            kept.extend(group)
            size += group_size
            return True

        with self._read() as db:
            coverage = {
                r["generation"]: r
                for r in db.execute(
                    'SELECT generation, extractor, "end" FROM coverage '
                    "WHERE generation IN (SELECT value FROM json_each(?))",
                    (_json_list([part.generation for part in parts]),),
                )
            }
            for part in parts:
                sql = (
                    'SELECT start, "end", role, text FROM passages '
                    "WHERE generation = ? AND start >= ? AND start < ?"
                )
                params: list[object] = [part.generation, part.start, part.end]
                if part.cap is not None:
                    sql += ' AND "end" <= ?'
                    params.append(part.cap)
                sql += " ORDER BY start DESC, id DESC"
                group: list[Passage] = []
                group_size = 0
                for r in db.execute(sql, params):
                    if group and r["start"] != group[0]["start"]:
                        if not keep(group, group_size):
                            cut = True
                            break
                        group, group_size = [], 0
                    group.append(
                        {
                            "start": r["start"],
                            "end": r["end"],
                            "role": r["role"],
                            "text": r["text"],
                        }
                    )
                    group_size += len(r["text"].encode("utf-8"))
                if not cut and group and not keep(group, group_size):
                    cut = True
                if cut:
                    break
        if cut:
            start = kept[-1]["start"]
        covered: list[CoveredPart] = []
        for part in reversed(parts):
            found = coverage.get(part.generation)
            if found is None:
                continue
            lo = max(part.start, start)
            hi = min(part.end, found["end"])
            if lo < hi:
                covered.append(
                    {"start": lo, "end": hi, "extractor": found["extractor"]}
                )
        kept.reverse()
        return PassageRead(start, covered, kept)

    # --- Text search ------------------------------------------------------

    def text_search(
        self, account: str, query: str, harness: str | None, limit: int
    ) -> list[TextHit]:
        """The passages of `account` that have `query` as a substring,
        without regard to case, best first. A query of less than 3
        characters finds nothing: the trigram index needs 3."""
        if len(query) < 3:
            return []
        phrase = '"' + query.replace('"', '""') + '"'
        sql = (
            "SELECT p.id, p.generation, p.harness, p.session_id, p.role, p.text, "
            "bm25(passages_fts) AS rank "
            "FROM passages_fts JOIN passages p ON p.id = passages_fts.rowid "
            "WHERE passages_fts MATCH :q AND p.account = :account"
        )
        params: dict[str, object] = {"q": phrase, "account": account, "limit": limit}
        if harness is not None:
            sql += " AND p.harness = :harness"
            params["harness"] = harness
        sql += " ORDER BY rank LIMIT :limit"
        with self._read() as db:
            rows = db.execute(sql, params).fetchall()
        return [
            TextHit(_passage(r), float(r["rank"]), snippet(r["text"], query))
            for r in rows
        ]

    # --- Vectors ----------------------------------------------------------

    def unembedded(self, model: str, limit: int) -> list[PassageRow]:
        """The next passages of the embedded roles that have no vectors of
        `model`, in the order of their ids."""
        with self._read() as db:
            row = db.execute(
                "SELECT value FROM meta WHERE key = ?", (_mark(model),)
            ).fetchone()
            after = int(row[0]) if row is not None else 0
            rows = db.execute(
                "SELECT id, generation, harness, session_id, role, text "
                "FROM passages WHERE id > ? AND role IN (SELECT value FROM "
                "json_each(?)) ORDER BY id LIMIT ?",
                (after, _json_list(list(EMBEDDED_ROLES)), limit),
            ).fetchall()
        return [_passage(r) for r in rows]

    def put_vectors(
        self,
        model: str,
        rows: Sequence[tuple[int, int, bytes]],
        done: int,
    ) -> None:
        """Add vectors `(passage, chunk, vector)` of `model`, and mark the
        passages up to id `done` as embedded. A passage that a purge or a
        replacement deleted gets no vector."""
        with self._write() as db:
            for passage, chunk, vector in rows:
                db.execute(
                    "INSERT INTO vectors (passage, chunk, model, account, vector) "
                    "SELECT id, ?, ?, account, ? FROM passages WHERE id = ?",
                    (chunk, model, vector, passage),
                )
            db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (_mark(model), str(done)),
            )

    def vectors(
        self, model: str, account: str, after: int
    ) -> list[tuple[int, int, bytes]]:
        """The vectors `(id, passage, vector)` of `model` and `account` with
        an id greater than `after`, in the order of their ids."""
        with self._read() as db:
            rows = db.execute(
                "SELECT id, passage, vector FROM vectors "
                "WHERE model = ? AND account = ? AND id > ? ORDER BY id",
                (model, account, after),
            ).fetchall()
        return [(r["id"], r["passage"], r["vector"]) for r in rows]

    def has_vectors(self, model: str) -> bool:
        with self._read() as db:
            row = db.execute(
                "SELECT 1 FROM vectors WHERE model = ? LIMIT 1", (model,)
            ).fetchone()
        return row is not None


def snippet(text: str, query: str) -> str:
    """The part of `text` around the first match of `query`, on one line,
    with the match between `SNIPPET_START` and `SNIPPET_END`. Without a
    match, the start of `text`."""
    flat = _SPACE.sub(" ", text).strip()
    needle = _SPACE.sub(" ", query).strip().lower()
    at = flat.lower().find(needle) if needle else -1
    # `lower` can change the length of a string; then the positions are not
    # the same, and the snippet has no marks.
    if at < 0 or len(flat.lower()) != len(flat):
        return _cut(flat, 0, _SNIPPET_BEFORE + _SNIPPET_AFTER)
    end = at + len(needle)
    lo = max(0, at - _SNIPPET_BEFORE)
    hi = min(len(flat), end + _SNIPPET_AFTER)
    head = ("…" if lo > 0 else "") + flat[lo:at]
    tail = flat[end:hi] + ("…" if hi < len(flat) else "")
    return f"{head}{SNIPPET_START}{flat[at:end]}{SNIPPET_END}{tail}"


def _cut(text: str, start: int, length: int) -> str:
    part = text[start : start + length]
    return part + ("…" if start + length < len(text) else "")


def _passage(r: sqlite3.Row) -> PassageRow:
    return PassageRow(
        r["id"], r["generation"], r["harness"], r["session_id"], r["role"], r["text"]
    )


def _mark(model: str) -> str:
    return f"embedded:{model}"


def _json_list(values: Sequence[object]) -> str:
    return json.dumps(list(values))
