# vim: filetype=python
"""The Hyperspace store: the SQLite index, generation files, and blobs.

The store implements the model in the spec: sessions, log files as trees of
generations, blob versions, placements, leases, conflicts, recovery forks,
grants, metadata events, and the read audit. It never parses file content.

All public methods are safe to call from more than one thread. Writes use
one connection behind one lock, so there is one writer at a time. Reads that
do not write use a pool of read connections and do not take that lock: in WAL
mode, each read transaction sees the last committed snapshot of the index
while the writer writes.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Concatenate

from framelog import FrameLog
from hyperspace_protocol import (
    DEFAULT_HARNESSES,
    MAX_BODY,
    REOPEN_NOTE_PREFIX,
    RESPONSE_OPERATIONS,
    ROOT,
    BlobManifest,
    BlobVersion,
    Branch,
    ForkEvent,
    GenerationCause,
    GenerationInfo,
    HeartbeatRequest,
    HeartbeatResponse,
    HostInfo,
    HostRecord,
    Launch,
    LaunchRequest,
    LaunchResponse,
    LaunchVerdict,
    Lease,
    Liveness,
    LogManifest,
    Manifest,
    PassageRange,
    Placement,
    PlacementCause,
    ProjectEvent,
    ProjectInfo,
    ProjectRef,
    ProjectRequest,
    ReadScope,
    RequestChange,
    RequestEvent,
    RequestPage,
    RequestState,
    RequestSummary,
    RootBody,
    RootEvent,
    RootRequest,
    SessionMetadata,
    SessionStateBody,
    SessionSummary,
    StatusEvent,
    StatusRequest,
    TeleportEvent,
    UnclosedSession,
    ValidationError,
    WakeReopen,
    WakeRequest,
    WakeVerdict,
    validate_metadata,
)
from objects import ObjectStore
from projects import Graph, Node
from search import SEARCH_FILE, SearchIndex, TextPart

# One activity record after the branch point makes a branch meaningful.
MEANINGFUL_ACTIVITY = 1

_MIGRATIONS: list[str] = [
    """
    CREATE TABLE hosts (
        account TEXT NOT NULL,
        name TEXT NOT NULL,
        info TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account, name)
    );
    CREATE TABLE sessions (
        id INTEGER PRIMARY KEY,
        account TEXT NOT NULL,
        harness TEXT NOT NULL,
        session_id TEXT NOT NULL,
        created TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'normal',
        conflicted_at TEXT,
        lease_state TEXT,
        lease_host TEXT,
        lease_workspace TEXT,
        lease_since TEXT,
        forked_from_session TEXT,
        forked_from_generation TEXT,
        forked_from_offset INTEGER,
        last_activity TEXT,
        UNIQUE (account, harness, session_id)
    );
    CREATE TABLE files (
        id INTEGER PRIMARY KEY,
        session INTEGER NOT NULL REFERENCES sessions (id),
        path TEXT NOT NULL,
        kind TEXT NOT NULL,
        UNIQUE (session, path)
    );
    CREATE TABLE generations (
        id TEXT PRIMARY KEY,
        file INTEGER NOT NULL REFERENCES files (id),
        parent TEXT REFERENCES generations (id),
        fork_offset INTEGER NOT NULL DEFAULT 0,
        cause TEXT NOT NULL,
        length INTEGER NOT NULL,
        activity INTEGER NOT NULL DEFAULT 0,
        host TEXT NOT NULL,
        created TEXT NOT NULL,
        last_append TEXT NOT NULL
    );
    CREATE INDEX generations_file ON generations (file);
    CREATE TABLE segments (
        generation TEXT NOT NULL REFERENCES generations (id),
        offset INTEGER NOT NULL,
        length INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        activity INTEGER NOT NULL,
        frame_offset INTEGER NOT NULL,
        frame_length INTEGER NOT NULL,
        host TEXT NOT NULL,
        workspace TEXT NOT NULL,
        received TEXT NOT NULL,
        PRIMARY KEY (generation, offset)
    );
    CREATE TABLE blob_versions (
        file INTEGER NOT NULL REFERENCES files (id),
        version INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        size INTEGER NOT NULL,
        host TEXT NOT NULL,
        created TEXT NOT NULL,
        PRIMARY KEY (file, version)
    );
    CREATE TABLE metadata_events (
        id INTEGER PRIMARY KEY,
        session INTEGER NOT NULL REFERENCES sessions (id),
        host TEXT NOT NULL,
        received TEXT NOT NULL,
        body TEXT NOT NULL
    );
    CREATE INDEX metadata_events_session ON metadata_events (session);
    CREATE TABLE placements (
        id INTEGER PRIMARY KEY,
        session INTEGER NOT NULL REFERENCES sessions (id),
        host TEXT NOT NULL,
        workspace TEXT NOT NULL,
        cwd TEXT,
        cause TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL
    );
    CREATE INDEX placements_session ON placements (session);
    CREATE TABLE teleports (
        id TEXT PRIMARY KEY,
        session INTEGER NOT NULL REFERENCES sessions (id),
        source TEXT,
        target_host TEXT NOT NULL,
        target_workspace TEXT NOT NULL,
        steal INTEGER NOT NULL,
        created TEXT NOT NULL
    );
    CREATE TABLE grants (
        session INTEGER NOT NULL REFERENCES sessions (id),
        host TEXT NOT NULL,
        granted_by TEXT NOT NULL,
        created TEXT NOT NULL,
        PRIMARY KEY (session, host)
    );
    CREATE TABLE read_audit (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        account TEXT NOT NULL,
        host TEXT NOT NULL,
        session INTEGER NOT NULL,
        what TEXT NOT NULL
    );
    CREATE TABLE purges (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        target TEXT NOT NULL,
        reason TEXT NOT NULL
    );
    """,
    # SQLite can give a new session the rowid of a purged session. Thus each
    # read audit row also keeps the external key of the session that it
    # records. The updates copy the key into the rows that exist.
    #
    # An old row has only the rowid, and the session that has that rowid now
    # can be a new session that took the rowid after a purge. That session
    # was created after the purge, and the purge was after the read. Thus the
    # updates copy the key only when the session was created before the read.
    # When the two times are equal, the updates copy the key only if no
    # session purge has the same time. All other rows keep a NULL key, which
    # means "unknown". The updates do not guess a key for these rows.
    """
    ALTER TABLE read_audit ADD COLUMN harness TEXT;
    ALTER TABLE read_audit ADD COLUMN session_id TEXT;
    UPDATE read_audit SET harness = (
        SELECT s.harness FROM sessions s
        WHERE s.id = read_audit.session AND s.account = read_audit.account
        AND (
            s.created < read_audit.ts
            OR (
                s.created = read_audit.ts
                AND NOT EXISTS (
                    SELECT 1 FROM purges p
                    WHERE p.ts = read_audit.ts AND p.target LIKE 'session %'
                )
            )
        )
    );
    UPDATE read_audit SET session_id = (
        SELECT s.session_id FROM sessions s
        WHERE s.id = read_audit.session AND s.account = read_audit.account
        AND s.harness = read_audit.harness
    )
    WHERE harness IS NOT NULL;
    """,
    # Status events are session data, so they are append-only. Heartbeats
    # and liveness are current state, and the store overwrites their rows.
    """
    CREATE TABLE status_events (
        session INTEGER NOT NULL REFERENCES sessions (id),
        seq INTEGER NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        wake TEXT,
        note TEXT,
        excerpt TEXT,
        source_kind TEXT NOT NULL,
        source_host TEXT NOT NULL,
        source_session TEXT,
        explicit INTEGER NOT NULL,
        received TEXT NOT NULL,
        PRIMARY KEY (session, seq)
    );
    CREATE TABLE host_heartbeats (
        account TEXT NOT NULL,
        host TEXT NOT NULL,
        source TEXT NOT NULL,
        received TEXT NOT NULL,
        interval INTEGER NOT NULL,
        final INTEGER NOT NULL,
        unclosed TEXT NOT NULL,
        PRIMARY KEY (account, host, source)
    );
    CREATE TABLE session_liveness (
        session INTEGER NOT NULL REFERENCES sessions (id),
        host TEXT NOT NULL,
        source TEXT NOT NULL,
        first_listed TEXT NOT NULL,
        last_listed TEXT NOT NULL,
        PRIMARY KEY (session, host, source)
    );
    """,
    # The session list sorts and filters in SQL. `status` is a copy of the
    # status of the latest status event, and `metadata` is a copy of the body
    # of the latest metadata event. Each write of such an event updates its
    # copy in the same transaction. The event tables stay the source of
    # truth.
    """
    ALTER TABLE sessions ADD COLUMN status TEXT;
    ALTER TABLE sessions ADD COLUMN metadata TEXT;
    UPDATE sessions SET status = (
        SELECT e.status FROM status_events e WHERE e.session = sessions.id
        ORDER BY e.seq DESC LIMIT 1
    );
    UPDATE sessions SET metadata = (
        SELECT m.body FROM metadata_events m WHERE m.session = sessions.id
        ORDER BY m.id DESC LIMIT 1
    );
    CREATE INDEX sessions_recent ON sessions (
        account, COALESCE(last_activity, created),
        status, lease_state, lease_host, harness
    );
    CREATE INDEX placements_host ON placements (host, session);
    CREATE INDEX placements_workspace ON placements (workspace, session);
    CREATE INDEX metadata_events_author ON metadata_events (session, host);
    """,
    # Child sessions. `parent` is a copy of `links.parent` of the latest
    # metadata, and `top_level` is 0 for a session with a parent or with
    # `automation` metadata. `add_metadata` updates them with `metadata`.
    # `top_level` is the last column of `sessions_recent`, so that the
    # filter `top_level=1` does not read the table row of a child session.
    """
    ALTER TABLE sessions ADD COLUMN parent TEXT;
    ALTER TABLE sessions ADD COLUMN top_level INTEGER NOT NULL DEFAULT 1;
    UPDATE sessions SET parent = json_extract(metadata, '$.links.parent')
    WHERE json_valid(metadata)
        AND json_type(metadata, '$.links.parent') = 'text'
        AND NOT EXISTS (
            SELECT 1 FROM json_each(metadata, '$.links') WHERE type != 'text'
        );
    UPDATE sessions SET top_level = 0
    WHERE parent IS NOT NULL
        OR (json_valid(metadata) AND json_type(metadata, '$.automation') = 'text');
    DROP INDEX sessions_recent;
    CREATE INDEX sessions_recent ON sessions (
        account, COALESCE(last_activity, created),
        status, lease_state, lease_host, harness, top_level
    );
    CREATE INDEX sessions_parent ON sessions (
        account, parent, COALESCE(last_activity, created)
    ) WHERE parent IS NOT NULL;
    """,
    # The newest event of each event table that has a copy in the session
    # row (see `_advance_copies`). A mark of 0 makes the next start fill the
    # copies of every session. Migrations 4 and 5 filled them, but this
    # migration cannot know that no older server wrote events after them.
    """
    CREATE TABLE copy_marks (
        events TEXT PRIMARY KEY,
        last_id INTEGER NOT NULL,
        last_key TEXT NOT NULL
    );
    INSERT INTO copy_marks VALUES ('status_events', 0, ''), ('metadata_events', 0, '');
    """,
    # Wakes. A session has at most one wake request; a new wake replaces it.
    # `run_started` is the start of the current run of a session on a host
    # and source. Unlike `first_listed`, a heartbeat gap does not reset it.
    # `wakes_received` and `wakes_interval` are the time and the interval of
    # the last heartbeat with `wakes: true` of the source.
    """
    CREATE TABLE wake_requests (
        session INTEGER PRIMARY KEY REFERENCES sessions (id),
        received TEXT NOT NULL,
        count INTEGER NOT NULL
    );
    ALTER TABLE session_liveness ADD COLUMN run_started TEXT;
    UPDATE session_liveness SET run_started = first_listed;
    ALTER TABLE host_heartbeats ADD COLUMN wakes_received TEXT;
    ALTER TABLE host_heartbeats ADD COLUMN wakes_interval INTEGER;
    """,
    # Tips that `recheck_conflict` found in a different tip (`within`) when
    # the tip had the length `length`, at the time `checked`. There are no
    # foreign keys, so that a purge by an older server does not fail on these
    # rows.
    """
    CREATE TABLE contained_tips (
        generation TEXT PRIMARY KEY,
        within TEXT NOT NULL,
        length INTEGER NOT NULL,
        checked TEXT NOT NULL
    );
    """,
    # A teleport id is unique in its session, not in the index. The client
    # chooses the id, so a global key would tell a client that an id of
    # another account exists. SQLite cannot change a primary key in place,
    # so the table is built again with the same columns in the same order.
    # An older server still reads and writes it.
    """
    CREATE TABLE teleports_by_session (
        id TEXT NOT NULL,
        session INTEGER NOT NULL REFERENCES sessions (id),
        source TEXT,
        target_host TEXT NOT NULL,
        target_workspace TEXT NOT NULL,
        steal INTEGER NOT NULL,
        created TEXT NOT NULL,
        PRIMARY KEY (session, id)
    );
    INSERT INTO teleports_by_session
        SELECT id, session, source, target_host, target_workspace, steal, created
        FROM teleports;
    DROP TABLE teleports;
    ALTER TABLE teleports_by_session RENAME TO teleports;
    """,
    # Launches (see the launch spec). `fields` is the JSON of the optional
    # fields of the request. `request_sha256` identifies the harness and all
    # fields of the request, so that a request id can be checked after the
    # prompt is deleted. `verdict` is the verdict of the first response.
    # `launches_received` and `launches_interval` are the time and the
    # interval of the last heartbeat with `launches: true` of the source.
    """
    CREATE TABLE launches (
        id TEXT PRIMARY KEY,
        account TEXT NOT NULL,
        harness TEXT NOT NULL,
        host TEXT NOT NULL,
        caller TEXT NOT NULL,
        fields TEXT NOT NULL,
        prompt TEXT,
        request TEXT,
        request_sha256 TEXT NOT NULL,
        verdict TEXT NOT NULL,
        state TEXT NOT NULL,
        session TEXT,
        reason TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL,
        claimed TEXT
    );
    CREATE INDEX launches_by_host ON launches (account, harness, host, state, created);
    CREATE INDEX launches_by_request ON launches (account, request)
    WHERE request IS NOT NULL;
    CREATE INDEX launches_claimed ON launches (claimed) WHERE state = 'claimed';
    ALTER TABLE host_heartbeats ADD COLUMN launches_received TEXT;
    ALTER TABLE host_heartbeats ADD COLUMN launches_interval INTEGER;
    """,
    # The launches that started a session, so that the first upload of a
    # session can find them and grant the session to their callers.
    """
    CREATE INDEX launches_by_session ON launches (account, harness, session)
    WHERE session IS NOT NULL;
    """,
    # Follow-up sessions. `origin` is a copy of `links.origin` of the latest
    # metadata, as `parent` is a copy of `links.parent`. An origin does not
    # change `top_level`.
    """
    ALTER TABLE sessions ADD COLUMN origin TEXT;
    UPDATE sessions SET origin = json_extract(metadata, '$.links.origin')
    WHERE json_valid(metadata)
        AND json_type(metadata, '$.links.origin') = 'text'
        AND NOT EXISTS (
            SELECT 1 FROM json_each(metadata, '$.links') WHERE type != 'text'
        );
    CREATE INDEX sessions_origin ON sessions (
        account, origin, COALESCE(last_activity, created)
    ) WHERE origin IS NOT NULL;
    """,
    # The harnesses that the launcher of a source can start, as a JSON list.
    # NULL: the heartbeat had no `harnesses` (DEFAULT_HARNESSES).
    """
    ALTER TABLE host_heartbeats ADD COLUMN harnesses TEXT;
    """,
    # Projects (see the projects spec). The event tables have no foreign
    # keys, so that a purge by an older server does not fail on their rows.
    # They name the session by its key, not by its row id, so that a session
    # that gets the row id of a purged session gets no events. `project` is
    # the project of the latest project event of the session, and
    # `continued_in` a copy of `links.continued_in` of the latest metadata.
    # `sessions_projects` holds all columns that the rules of projects read,
    # so that the read of the rows of an account does not read the table.
    """
    CREATE TABLE project_events (
        account TEXT NOT NULL,
        harness TEXT NOT NULL,
        session_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        project TEXT NOT NULL,
        note TEXT,
        source_kind TEXT NOT NULL,
        source_host TEXT NOT NULL,
        source_session TEXT,
        received TEXT NOT NULL,
        PRIMARY KEY (account, harness, session_id, seq)
    );
    CREATE TABLE root_events (
        account TEXT NOT NULL,
        seq INTEGER NOT NULL,
        session_id TEXT,
        source_kind TEXT NOT NULL,
        source_host TEXT NOT NULL,
        source_session TEXT,
        received TEXT NOT NULL,
        PRIMARY KEY (account, seq)
    );
    ALTER TABLE sessions ADD COLUMN project TEXT;
    ALTER TABLE sessions ADD COLUMN continued_in TEXT;
    UPDATE sessions SET continued_in = json_extract(metadata, '$.links.continued_in')
    WHERE json_valid(metadata)
        AND json_type(metadata, '$.links.continued_in') = 'text'
        AND NOT EXISTS (
            SELECT 1 FROM json_each(metadata, '$.links') WHERE type != 'text'
        );
    CREATE INDEX sessions_projects ON sessions (
        account, session_id, harness, status, top_level, project, origin,
        continued_in
    );
    """,
    # The end of the last committed frame of each generation. `Store.recover`
    # reads it at startup. The triggers update it on each segment write,
    # including the writes of an older server.
    """
    ALTER TABLE generations ADD COLUMN frame_end INTEGER NOT NULL DEFAULT 0;
    UPDATE generations SET frame_end = COALESCE(
        (SELECT MAX(s.frame_offset + s.frame_length) FROM segments s
         WHERE s.generation = generations.id), 0);
    CREATE TRIGGER segments_frame_end_insert AFTER INSERT ON segments
    BEGIN
        UPDATE generations
        SET frame_end = MAX(frame_end, NEW.frame_offset + NEW.frame_length)
        WHERE id = NEW.generation;
    END;
    CREATE TRIGGER segments_frame_end_update
    AFTER UPDATE OF generation, frame_offset, frame_length ON segments
    BEGIN
        UPDATE generations
        SET frame_end = MAX(frame_end, NEW.frame_offset + NEW.frame_length)
        WHERE id = NEW.generation;
    END;
    """,
    # Each row keeps the submitted change. The current flag and the delivery
    # state are indexes into this history. Only create and amend store the
    # details. Other events refer to the version that the sender saw.
    """
    CREATE TABLE request_events (
        session INTEGER NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        event_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        body TEXT NOT NULL,
        details_seq INTEGER NOT NULL,
        host TEXT NOT NULL,
        received TEXT NOT NULL,
        created TEXT NOT NULL,
        state TEXT NOT NULL,
        kind TEXT NOT NULL,
        urgent INTEGER NOT NULL,
        blocked INTEGER NOT NULL,
        current INTEGER NOT NULL,
        delivery TEXT,
        PRIMARY KEY (session, seq),
        UNIQUE (session, event_id),
        UNIQUE (session, request_id, revision)
    );
    CREATE UNIQUE INDEX request_current ON request_events (session, request_id)
        WHERE current = 1;
    CREATE INDEX request_outstanding ON request_events
        (session, seq, created, kind, urgent, blocked)
        WHERE current = 1 AND state IN ('open', 'acknowledged');
    CREATE INDEX request_pending ON request_events (session, seq)
        WHERE delivery = 'pending';
    """,
]

_REQUEST_SELECT = """
    SELECT e.*, d.body AS definition FROM request_events e
    JOIN request_events d ON d.session = e.session AND d.seq = e.details_seq
"""

# `recheck_conflict` compares two branches in pieces of this size.
_COMPARE_WINDOW = 8 * 1024 * 1024

# The event tables whose latest event has a copy in the session row, with an
# expression that identifies an event. A server before migration 4 writes
# events and does not update the copies. This server moves a mark only in
# `_advance_copies`, which first makes the copies of all events above the
# mark current. Thus an event above the mark, or a mark whose event is gone
# or is a different event (a deleted row whose id SQLite gave again), shows
# a write that did not update the copies.
_COPY_MARKS = {
    "status_events": "session || ':' || seq || ':' || received",
    "metadata_events": "session || ':' || received",
}
# The statements that fill the copies of the sessions that `{where}` selects,
# from their events. The same rules as migrations 4 and 5.
_FILL_COPIES = {
    "status_events": [
        """
        UPDATE sessions SET status = (
            SELECT e.status FROM status_events e WHERE e.session = sessions.id
            ORDER BY e.seq DESC LIMIT 1
        ) WHERE {where}
        """
    ],
    "metadata_events": [
        """
        UPDATE sessions SET metadata = (
            SELECT m.body FROM metadata_events m WHERE m.session = sessions.id
            ORDER BY m.id DESC LIMIT 1
        ) WHERE {where}
        """,
        """
        UPDATE sessions SET parent = CASE
            WHEN json_valid(metadata)
                AND json_type(metadata, '$.links.parent') = 'text'
                AND NOT EXISTS (
                    SELECT 1 FROM json_each(metadata, '$.links')
                    WHERE type != 'text'
                )
            THEN json_extract(metadata, '$.links.parent')
        END WHERE {where}
        """,
        """
        UPDATE sessions SET origin = CASE
            WHEN json_valid(metadata)
                AND json_type(metadata, '$.links.origin') = 'text'
                AND NOT EXISTS (
                    SELECT 1 FROM json_each(metadata, '$.links')
                    WHERE type != 'text'
                )
            THEN json_extract(metadata, '$.links.origin')
        END WHERE {where}
        """,
        """
        UPDATE sessions SET continued_in = CASE
            WHEN json_valid(metadata)
                AND json_type(metadata, '$.links.continued_in') = 'text'
                AND NOT EXISTS (
                    SELECT 1 FROM json_each(metadata, '$.links')
                    WHERE type != 'text'
                )
            THEN json_extract(metadata, '$.links.continued_in')
        END WHERE {where}
        """,
        """
        UPDATE sessions SET top_level = CASE
            WHEN parent IS NOT NULL
                OR (json_valid(metadata)
                    AND json_type(metadata, '$.automation') = 'text')
            THEN 0 ELSE 1
        END WHERE {where}
        """,
    ],
}

log = logging.getLogger("hyperspace.store")

# Read access to the session `s` for the host `:host`, for scopes other than
# `all`. `:granted` is 1 for the `granted` scope.
#
# Only a held lease gives read access. A lease reserved for a host does not:
# a surrender needs only the append scope, so a reserve must not work as a
# grant. Metadata and blobs can arrive before the first generation. Their
# stored authors give access without a placement or an early lease.
_READABLE = """(
    (s.lease_state = 'held' AND s.lease_host = :host)
    OR EXISTS (
        SELECT 1 FROM placements p WHERE p.session = s.id AND p.host = :host
    )
    OR EXISTS (
        SELECT 1 FROM files f JOIN generations g ON g.file = f.id
        WHERE f.session = s.id AND g.host = :host
    )
    OR EXISTS (
        SELECT 1 FROM metadata_events m WHERE m.session = s.id AND m.host = :host
    )
    OR EXISTS (
        SELECT 1 FROM files f JOIN blob_versions b ON b.file = f.id
        WHERE f.session = s.id AND b.host = :host
    )
    OR (:granted AND EXISTS (
        SELECT 1 FROM grants gr WHERE gr.session = s.id AND gr.host = :host
    ))
)"""

# The sort key of the session list, and its order. The public key of the
# session breaks ties, so that the order is total and a cursor does not show
# row ids. The index `sessions_recent` starts with the same expression, so
# SQLite reads the rows in this order and sorts only the rows that have the
# same time. The other columns of the index let SQLite refuse a row for the
# status, lease, and harness filters, and for read access, without a read of
# the table row.
_SORT_KEY = "COALESCE(s.last_activity, s.created)"
_RECENT = f"{_SORT_KEY} DESC, s.harness DESC, s.session_id DESC"

# The wake request `w` of the session `s` is pending: the session is not
# `done`, and no run of the session started after the request. The session
# state and the filter `wake=pending` use the same rule.
_WAKE_PENDING = """(
    (s.status IS NULL OR s.status != 'done')
    AND NOT EXISTS (
        SELECT 1 FROM session_liveness l
        WHERE l.session = s.id AND l.run_started > w.received
    )
)"""


# 1 if the `continued-in` link of the session `s` can count (see
# `Store._graph`): the session has no link, or the host of the latest
# metadata of `s` holds the lease of each session with the target id, has a
# placement of it, or wrote metadata of it. With no such session, the link
# counts. Each session with the id must pass, so that a session of a
# different harness with the same id does not give access. Only the sessions
# with a link run the subqueries.
_CONTINUED_OK = """(
    s.continued_in IS NULL
    OR NOT EXISTS (
        SELECT 1 FROM sessions t
        WHERE t.account = s.account AND t.session_id = s.continued_in
        AND NOT (
            -- `IS`, not `=`: with no lease, `=` gives NULL, and `NOT NULL`
            -- would not keep the row.
            (t.lease_state IS 'held' AND t.lease_host IS COALESCE((
                SELECT m.host FROM metadata_events m
                WHERE m.session = s.id ORDER BY m.id DESC LIMIT 1
            ), ''))
            OR EXISTS (
                SELECT 1 FROM placements p
                WHERE p.session = t.id AND p.host = (
                    SELECT m.host FROM metadata_events m
                    WHERE m.session = s.id ORDER BY m.id DESC LIMIT 1
                )
            )
            OR EXISTS (
                SELECT 1 FROM metadata_events m2
                WHERE m2.session = t.id AND m2.host = (
                    SELECT m.host FROM metadata_events m
                    WHERE m.session = s.id ORDER BY m.id DESC LIMIT 1
                )
            )
        )
    )
)"""


@dataclass(frozen=True)
class ListPosition:
    """The position of a session in the session list."""

    sort_key: str
    harness: str
    session_id: str


# A heartbeat expires after this many of its intervals.
HEARTBEAT_EXPIRY = 3

# A launch that stays `claimed` this long with no linked session fails with
# the reason NO_SESSION_REPORTED.
LAUNCH_CLAIM_TIMEOUT = timedelta(minutes=10)
NO_SESSION_REPORTED = "no session reported"
# The time for which the store keeps the request id of a launch.
LAUNCH_REQUEST_TTL = timedelta(hours=24)
# The largest number of launches in one list of pending launches.
MAX_PENDING_LAUNCHES = 100

# The page cache of the writer connection.
WRITE_CACHE_BYTES = 128 * 1024**2
# The defaults for the pool of read connections. The server gets its values
# from its settings. Each read connection has its own page cache, so the
# caches of the pool use at most READ_CONNECTIONS * READ_CACHE_BYTES.
READ_CONNECTIONS = 8
READ_CACHE_BYTES = 16 * 1024**2
# The defaults for the background queue of read audit rows.
AUDIT_FLUSH_SECONDS = 1.0
AUDIT_BATCH_SIZE = 500
AUDIT_MAX_QUEUED = 10_000
# The admin scripts open the same index while the server runs, so a
# connection waits for their locks.
_BUSY_TIMEOUT_MS = 10000


@dataclass
class Waits:
    """The time in seconds that the store calls of one context waited for
    the writer connection and for a read connection."""

    writer: float = 0.0
    reader: float = 0.0


_waits: ContextVar[Waits | None] = ContextVar("hyperspace_store_waits", default=None)


@contextmanager
def track_waits() -> Iterator[Waits]:
    """Add the waits of the store calls in this context to one `Waits`.

    A worker thread of `run_in_threadpool` runs in a copy of the context. The
    copy refers to the same `Waits`, so the waits in that thread count too.
    """
    waits = Waits()
    token = _waits.set(waits)
    try:
        yield waits
    finally:
        _waits.reset(token)


def _add_wait(writer: bool, seconds: float) -> None:
    waits = _waits.get()
    if waits is None:
        return
    if writer:
        waits.writer += seconds
    else:
        waits.reader += seconds


class StoreError(Exception):
    """A request that the store refuses. `code` is a short machine name."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


class NotFound(StoreError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("not_found", detail)


class SessionDone(StoreError):
    """A wake for a `done` session. `note` is the outcome note of the
    `done`, if it has one."""

    def __init__(self, note: str | None) -> None:
        super().__init__(
            "session_done", f"session done: {note}" if note else "session done"
        )
        self.note = note


class Conflict(StoreError):
    """An append whose base length is not the generation length."""

    def __init__(self, generation: str, length: int) -> None:
        super().__init__("conflict", f"generation {generation} has length {length}")
        self.generation = generation
        self.length = length
        self.session: SessionStateBody | None = None


class StaleStatus(StoreError):
    """A status write whose base is not the latest status event."""

    def __init__(self, current: StatusEvent | None) -> None:
        seq = current["seq"] if current is not None else 0
        super().__init__("stale_status", f"the latest status event is {seq}")
        self.current = current


class StaleProject(StoreError):
    """A project write whose base is not the latest project event."""

    def __init__(self, current: ProjectEvent | None) -> None:
        seq = current["seq"] if current is not None else 0
        super().__init__("stale_project", f"the latest project event is {seq}")
        self.current = current


class StaleRoot(StoreError):
    """A write of the root pointer whose base is not the latest root
    event."""

    def __init__(self, current: RootBody) -> None:
        super().__init__("stale_root", f"the latest root event is {current['seq']}")
        self.current = current


@dataclass(frozen=True)
class SessionKey:
    account: str
    harness: str
    session_id: str


@dataclass(frozen=True)
class Writer:
    """The host and workspace that send a write."""

    account: str
    host: str
    workspace: str


@dataclass
class _Gen:
    id: str
    file: int
    parent: str | None
    fork_offset: int
    cause: str
    length: int
    activity: int
    host: str
    created: str
    last_append: str


@dataclass(frozen=True)
class _Step:
    gen: _Gen
    exit: int | None


def _request_transition(event: RequestEvent, change: RequestChange) -> RequestState:
    """Check a change to the current revision of an outstanding request."""
    kind = event["details"]["kind"]
    op = change["operation"]
    if op == "amend":
        if change["details"]["kind"] != kind:
            raise ValidationError("cannot change the kind of a request")
        return "open"
    if op == "acknowledge":
        if event["state"] == "acknowledged":
            raise StoreError("already_acknowledged", "already acknowledged")
        return "resolved" if kind == "notice" else "acknowledged"
    if op == "withdraw":
        return "withdrawn"
    if op == "respond":
        if kind != "question":
            raise ValidationError("only a question takes an answer")
        if "choice" in change and change["choice"] not in event["details"].get(
            "choices", []
        ):
            raise ValidationError("unknown choice")
    elif op == "complete":
        if kind != "action":
            raise ValidationError("only an action takes completion")
    elif op != "resolve":
        raise ValidationError("unknown request operation")
    return "resolved"


def _gen_from_row(row: sqlite3.Row) -> _Gen:
    return _Gen(
        id=row["id"],
        file=row["file"],
        parent=row["parent"],
        fork_offset=row["fork_offset"],
        cause=row["cause"],
        length=row["length"],
        activity=row["activity"],
        host=row["host"],
        created=row["created"],
        last_append=row["last_append"],
    )


_ISO_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime(_ISO_FORMAT)


def _parse_iso(value: str) -> datetime:
    return datetime.strptime(value, _ISO_FORMAT).replace(tzinfo=UTC)


def _past_expiry(received: str, interval: int, now: str) -> bool:
    """True if a heartbeat at `received` with `interval` expired at `now`."""
    age = _parse_iso(now) - _parse_iso(received)
    return age > timedelta(seconds=HEARTBEAT_EXPIRY * interval)


def _harnesses(heartbeat: sqlite3.Row) -> list[str]:
    """The harnesses that the launcher of a heartbeat's source can start."""
    if heartbeat["harnesses"] is None:
        return list(DEFAULT_HARNESSES)
    return json.loads(heartbeat["harnesses"])


def _has_text(metadata: SessionMetadata, state: SessionStateBody, needle: str) -> bool:
    """True if the title or the status note has `needle`, which is lower
    case."""
    status = state.get("status")
    note = status.get("note", "") if status is not None else ""
    return needle in (metadata.get("title") or "").lower() or needle in note.lower()


def _statements(script: str) -> list[str]:
    """The SQL statements of `script`. The body of a trigger contains `;`, so
    a statement ends only at a `;` where it is complete."""
    out: list[str] = []
    current = ""
    for piece in script.split(";"):
        current += piece + ";"
        if sqlite3.complete_statement(current):
            if current.replace(";", " ").strip():
                out.append(current)
            current = ""
    if current.replace(";", " ").strip():
        out.append(current)
    return out


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(12)}"


def _reading[**P, R](
    method: Callable[Concatenate[Store, P], R],
) -> Callable[Concatenate[Store, P], R]:
    """Run a read method in one read transaction (see `Store._read`)."""

    @functools.wraps(method)
    def wrapper(self: Store, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._read():
            return method(self, *args, **kwargs)

    return wrapper


class _ReadPool:
    """Read-only connections to the index, for reads that do not write.

    The pool opens a connection when a read needs one, and keeps at most
    `size` connections. When all of them are in use, a read waits for one.
    Thus the page caches of the pool use at most `size` * `cache_bytes`.
    """

    def __init__(self, path: Path, size: int, cache_bytes: int) -> None:
        if size < 1:
            raise ValueError("the read pool needs at least one connection")
        if cache_bytes < 0:
            raise ValueError("the read cache size must not be negative")
        self._path = path
        self._size = size
        self._cache_kib = cache_bytes // 1024
        self._idle: list[sqlite3.Connection] = []
        self._open = 0
        self._closed = False
        self._cond = threading.Condition()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            # A negative size is in KiB.
            db.execute(f"PRAGMA cache_size = {-self._cache_kib}")
            # A read path must never write. With this setting, a write fails.
            db.execute("PRAGMA query_only = ON")
        except BaseException:
            db.close()
            raise
        return db

    def acquire(self) -> sqlite3.Connection:
        with self._cond:
            while True:
                if self._closed:
                    raise sqlite3.ProgrammingError("the store is closed")
                if self._idle:
                    # The connection that was used last has the warmest cache.
                    return self._idle.pop()
                if self._open < self._size:
                    self._open += 1
                    break
                self._cond.wait()
        try:
            return self._connect()
        except BaseException:
            with self._cond:
                self._open -= 1
                self._cond.notify()
            raise

    def release(self, db: sqlite3.Connection, reuse: bool) -> None:
        with self._cond:
            if reuse and not self._closed:
                self._idle.append(db)
                self._cond.notify()
                return
            self._open -= 1
            self._cond.notify()
        db.close()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            idle, self._idle = self._idle, []
            self._open -= len(idle)
            self._cond.notify_all()
        for db in idle:
            db.close()


@dataclass(frozen=True)
class _AuditEntry:
    """One row to insert into `read_audit`."""

    ts: str
    account: str
    host: str
    session: int
    harness: str
    session_id: str
    what: str


class _AuditQueue:
    """Bounded queue that writes read audit rows in background batches.

    Audited reads put their rows here after they release their read
    connection, so they do not wait for the writer connection or an fsync.
    A daemon thread starts on the first row and commits batches at most
    `flush_seconds` after the oldest queued row, or at once when the queue
    reaches `batch_size`. When the queue reaches `max_queued`, callers wait
    for space so that the queue stays bounded and drops no rows.

    Lock order: `_flush_lock`, then the store writer lock, then `_cond`.
    """

    def __init__(
        self,
        write_batch: Callable[[Sequence[_AuditEntry]], None],
        flush_seconds: float = AUDIT_FLUSH_SECONDS,
        batch_size: int = AUDIT_BATCH_SIZE,
        max_queued: int = AUDIT_MAX_QUEUED,
    ) -> None:
        if flush_seconds < 0:
            raise ValueError("audit_flush_seconds must not be negative")
        if batch_size < 1:
            raise ValueError("audit_batch_size must be at least 1")
        if max_queued < 1:
            raise ValueError("audit_max_queued must be at least 1")
        self._write_batch = write_batch
        self._flush_seconds = flush_seconds
        self._batch_size = batch_size
        self._max_queued = max_queued
        self._cond = threading.Condition()
        self._flush_lock = threading.Lock()
        self._pending: deque[_AuditEntry] = deque()
        self._enqueued = 0
        self._flushed = 0
        self._deadline: float | None = None
        self._started = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def enqueue(self, entries: Sequence[_AuditEntry]) -> None:
        if not entries:
            return
        with self._cond:
            while (
                not self._closed
                and (self._enqueued - self._flushed) >= self._max_queued
            ):
                self._cond.notify_all()
                self._cond.wait()
            if self._closed:
                raise sqlite3.ProgrammingError("the store is closed")
            if not self._started:
                self._started = True
                self._thread = threading.Thread(
                    target=self._run,
                    name="hyperspace-audit-flusher",
                    daemon=True,
                )
                self._thread.start()
            if not self._pending:
                self._deadline = time.monotonic() + self._flush_seconds
            self._pending.extend(entries)
            self._enqueued += len(entries)
            self._cond.notify_all()

    def _drain_batch(self) -> int:
        with self._flush_lock:
            with self._cond:
                if not self._pending:
                    return 0
                count = min(len(self._pending), self._batch_size)
                batch = [self._pending.popleft() for _ in range(count)]
                self._deadline = (
                    time.monotonic() + self._flush_seconds if self._pending else None
                )
            try:
                self._write_batch(batch)
            except BaseException:
                with self._cond:
                    self._pending.extendleft(reversed(batch))
                    self._deadline = time.monotonic() + self._flush_seconds
                    self._cond.notify_all()
                raise
            with self._cond:
                self._flushed += len(batch)
                self._cond.notify_all()
            return len(batch)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    if self._closed:
                        return
                    self._cond.wait()
                if (
                    not self._closed
                    and len(self._pending) < self._batch_size
                    and self._deadline is not None
                ):
                    wait = self._deadline - time.monotonic()
                    if wait > 0:
                        self._cond.wait(timeout=wait)
                        continue
            try:
                self._drain_batch()
            except Exception:
                log.exception("the read audit flush failed")
                with self._cond:
                    if self._closed:
                        return
                    self._cond.wait(timeout=max(self._flush_seconds, 0.1))

    def flush(self) -> None:
        """Commit every row that was queued before this call."""
        with self._cond:
            target = self._enqueued
        while True:
            with self._cond:
                if self._flushed >= target:
                    return
            self._drain_batch()

    def close(self) -> None:
        """Stop the background thread and commit all queued rows."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join()
        try:
            self.flush()
        except sqlite3.Error:
            log.exception("the final read audit flush failed")


class Store:
    def __init__(
        self,
        data_dir: Path,
        clock: Callable[[], datetime] | None = None,
        read_connections: int = READ_CONNECTIONS,
        read_cache_bytes: int = READ_CACHE_BYTES,
        on_writer_hold: Callable[[float], None] | None = None,
        audit_flush_seconds: float = AUDIT_FLUSH_SECONDS,
        audit_batch_size: int = AUDIT_BATCH_SIZE,
        audit_max_queued: int = AUDIT_MAX_QUEUED,
    ) -> None:
        """`on_writer_hold` gets the time in seconds that each write
        transaction held the writer connection, with its commit."""
        self.data_dir = data_dir
        self._on_writer_hold = on_writer_hold
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        # `db` is the connection of the current transaction of the thread.
        self._local = threading.local()
        data_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir = data_dir / "logs"
        self.objects = ObjectStore(data_dir / "objects")
        path = self.index_path = data_dir / "index.sqlite3"
        self._writer = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None
        )
        self._writer.row_factory = sqlite3.Row
        self._writer.execute("PRAGMA journal_mode = WAL")
        self._writer.execute("PRAGMA foreign_keys = ON")
        self._writer.execute("PRAGMA synchronous = FULL")
        self._writer.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        # A negative size is in KiB.
        self._writer.execute(f"PRAGMA cache_size = {-(WRITE_CACHE_BYTES // 1024)}")
        self._migrate()
        self._repair_copies()
        self._readers = _ReadPool(path, read_connections, read_cache_bytes)
        self._audit = _AuditQueue(
            self._write_audit_batch,
            flush_seconds=audit_flush_seconds,
            batch_size=audit_batch_size,
            max_queued=audit_max_queued,
        )
        # Opened on first use (see `search_index`).
        self._search: SearchIndex | None = None
        self._search_lock = threading.Lock()
        # Recovery (see `recover`) is not done here: only the server calls it,
        # at startup. An admin script that runs beside the server must not cut
        # a frame that the server is writing.

    # --- Infrastructure -------------------------------------------------

    @property
    def _db(self) -> sqlite3.Connection:
        """The connection of the current transaction of this thread: a read
        connection in `_read`, else the writer connection."""
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        return self._writer if db is None else db

    def flush_audit(self) -> None:
        """Commit every read audit row that was queued before this call."""
        self._audit.flush()

    def checkpoint(self) -> bool:
        """Flush queued read audit rows and empty the WAL files of the index,
        and of the search data if it is open. Return True if all of them are
        empty.

        The first open of a database reads its WAL frames. On network storage
        with a cold page cache, a checkpoint at shutdown makes the next start
        faster."""
        self._audit.flush()
        with self._lock:
            row = self._writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        done = row[0] == 0
        if self._search is not None:
            done = self._search.checkpoint() and done
        return done

    def close(self) -> None:
        self._audit.close()
        self._readers.close()
        self._writer.close()

    def now(self) -> str:
        return _iso(self._clock())

    def _migrate(self) -> None:
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
            )
            row = self._db.execute("SELECT version FROM schema_version").fetchone()
            version = row["version"] if row else 0
            if row is None:
                self._db.execute("INSERT INTO schema_version VALUES (0)")
            if version == len(_MIGRATIONS):
                return
            # A migration can read all rows of a large table, which on slow
            # storage takes minutes. These lines tell an operator why.
            log.info(
                "migrating the index from version %d to %d", version, len(_MIGRATIONS)
            )
            start = time.monotonic()
            for index in range(version, len(_MIGRATIONS)):
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _statements(_MIGRATIONS[index]):
                        self._db.execute(statement)
                    self._db.execute(
                        "UPDATE schema_version SET version = ?", (index + 1,)
                    )
                    self._db.execute("COMMIT")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
            log.info("migrated the index in %.3fs", time.monotonic() - start)

    def _repair_copies(self) -> None:
        """Fill the copies of the latest status and metadata in the session
        rows again where a server that does not keep them wrote events, for
        example after a rollback to an older server and a new upgrade."""
        with self._tx():
            for table in _COPY_MARKS:
                self._advance_copies(table)
            self._repair_projects()

    def _repair_projects(self) -> None:
        """Remove the project events of sessions that do not exist, and make
        the copies of the latest project current. An older server does not
        write project events, but its purge keeps them and its writes do not
        set the copies."""
        self._db.execute(
            "DELETE FROM project_events WHERE NOT EXISTS (SELECT 1 FROM sessions s "
            "WHERE s.account = project_events.account "
            "AND s.harness = project_events.harness "
            "AND s.session_id = project_events.session_id)"
        )
        latest = (
            "(SELECT e.project FROM project_events e WHERE e.account = s.account "
            "AND e.harness = s.harness AND e.session_id = s.session_id "
            "ORDER BY e.seq DESC LIMIT 1)"
        )
        # Only a session with a project copy or with project events can have
        # a wrong copy. Check only these sessions, so that startup does not
        # scan the whole sessions table.
        self._db.execute(
            f"UPDATE sessions AS s SET project = {latest} "
            "WHERE s.id IN (SELECT id FROM sessions WHERE project IS NOT NULL "
            "UNION SELECT x.id FROM project_events e JOIN sessions x "
            "ON x.account = e.account AND x.harness = e.harness "
            "AND x.session_id = e.session_id) "
            f"AND s.project IS NOT {latest}"
        )

    def _advance_copies(self, table: str, written: int | None = None) -> None:
        """Make the copies of every event of `table` above its mark current,
        then set the mark to the newest event. `written` is the id of an
        event that the caller wrote and copied in this transaction.

        Only the sessions with events above the mark get new copies, so that
        with no such event this is one indexed query. If the event of the
        mark is gone or is a different event (SQLite can give the id of a
        deleted row again), all sessions get new copies. Each write and each
        purge goes through here, so that no mark passes an event whose copy
        another server did not write."""
        mark = self._db.execute(
            "SELECT last_id, last_key FROM copy_marks WHERE events = ?", (table,)
        ).fetchone()
        last_id = mark["last_id"] if mark is not None else 0
        trusted = mark is not None
        if trusted and last_id:
            row = self._db.execute(
                f"SELECT {_COPY_MARKS[table]} AS k FROM {table} WHERE rowid = ?",
                (last_id,),
            ).fetchone()
            trusted = row is not None and row["k"] == mark["last_key"]
        params = {"mark": last_id, "written": -1 if written is None else written}
        newer = f"SELECT session FROM {table} WHERE rowid > :mark AND rowid != :written"
        if not trusted:
            where = "1"
            log.warning("%s: the mark is not valid; new copies for all", table)
        elif self._db.execute(f"{newer} LIMIT 1", params).fetchone() is not None:
            where = f"id IN ({newer})"
            count = self._db.execute(
                f"SELECT COUNT(DISTINCT session) AS n FROM ({newer})", params
            ).fetchone()["n"]
            log.info("%s: new copies for %d sessions", table, count)
        else:
            where = None
        if where is not None:
            for statement in _FILL_COPIES[table]:
                self._db.execute(statement.format(where=where), params)
        self._set_mark(table)

    def _set_mark(self, table: str) -> None:
        """Set the mark of `table` to its newest event. Only after
        `_advance_copies` in the same transaction."""
        self._db.execute(
            "INSERT OR REPLACE INTO copy_marks (events, last_id, last_key) "
            f"SELECT ?, m.id, COALESCE((SELECT {_COPY_MARKS[table]} FROM {table} "
            f"WHERE rowid = m.id), '') "
            f"FROM (SELECT COALESCE(MAX(rowid), 0) AS id FROM {table}) m",
            (table,),
        )

    def _tx(self) -> _Transaction:
        return _Transaction(self)

    @contextmanager
    def _read(self) -> Iterator[None]:
        """Run the body in one deferred read transaction on a read
        connection, without the store lock. The body sees one committed
        snapshot of the index, and a write in another thread or process does
        not wait for it.

        In a transaction of this thread, the body uses that transaction, so
        that it sees the uncommitted writes of that transaction.
        """
        if getattr(self._local, "db", None) is not None:
            yield
            return
        start = time.monotonic()
        db = self._readers.acquire()
        _add_wait(False, time.monotonic() - start)
        self._local.db = db
        try:
            db.execute("BEGIN")
            yield
        finally:
            self._local.db = None
            reuse = True
            try:
                if db.in_transaction:
                    db.execute("ROLLBACK")
            except sqlite3.Error:
                reuse = False
            self._readers.release(db, reuse)

    def recover(self) -> list[str]:
        """Cut generation files to the end of their last committed frame.

        Return the ids of the generations whose files were longer.
        """
        cut: list[str] = []
        with self._lock:
            # This reads only the generations, not all segments. On network
            # storage with a cold page cache, the bytes that startup reads
            # set the time until the server listens.
            rows = self._db.execute(
                "SELECT id, frame_end AS end_ FROM generations"
            ).fetchall()
            for row in rows:
                if self._framelog(row["id"]).truncate(row["end_"]):
                    cut.append(row["id"])
            self.objects.clean_temporary()
        return cut

    def _framelog(self, generation: str) -> FrameLog:
        return FrameLog(self.logs_dir / f"{generation}.zst")

    # --- Hosts ----------------------------------------------------------

    def register_host(self, account: str, name: str, info: HostInfo) -> HostRecord:
        now = self.now()
        with self._tx():
            self._db.execute(
                """
                INSERT INTO hosts (account, name, info, registered_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (account, name)
                DO UPDATE SET info = excluded.info, updated_at = excluded.updated_at
                """,
                (account, name, json.dumps(info), now, now),
            )
            record = self.get_host(account, name)
        assert record is not None
        return record

    @_reading
    def get_host(self, account: str, name: str) -> HostRecord | None:
        row = self._db.execute(
            "SELECT * FROM hosts WHERE account = ? AND name = ?", (account, name)
        ).fetchone()
        if row is None:
            return None
        return self._host_record(row)

    @_reading
    def list_hosts(self, account: str) -> list[HostRecord]:
        rows = self._db.execute(
            "SELECT * FROM hosts WHERE account = ? ORDER BY name", (account,)
        ).fetchall()
        return [self._host_record(r) for r in rows]

    @staticmethod
    def _host_record(row: sqlite3.Row) -> HostRecord:
        info: dict[str, Any] = json.loads(row["info"])
        # Older servers stored a host kind.
        info.pop("kind", None)
        record: dict[str, Any] = {
            **info,
            "name": row["name"],
            "registered_at": row["registered_at"],
            "updated_at": row["updated_at"],
        }
        return record  # type: ignore[return-value]

    # --- Sessions -------------------------------------------------------

    def _session_row(self, key: SessionKey) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM sessions WHERE account = ? AND harness = ? AND session_id = ?",
            (key.account, key.harness, key.session_id),
        ).fetchone()

    def _require_session(self, key: SessionKey) -> sqlite3.Row:
        row = self._session_row(key)
        if row is None:
            raise NotFound("session")
        return row

    def _ensure_session(self, key: SessionKey, host: str) -> sqlite3.Row:
        """The session row. If there is none, make it for a first write by
        `host`, and grant the session to the callers of the launches of
        `host` that this session started (a link can come before the first
        upload)."""
        row = self._session_row(key)
        if row is not None:
            return row
        self._db.execute(
            "INSERT INTO sessions (account, harness, session_id, created) "
            "VALUES (?, ?, ?, ?)",
            (key.account, key.harness, key.session_id, self.now()),
        )
        row = self._session_row(key)
        assert row is not None
        # A session has few launches, but a host can have many started
        # launches. With no statistics, SQLite 3.54 uses launches_by_host,
        # because it matches four terms of the query, and reads all of them.
        # This query fails if launches_by_session is dropped.
        launches = self._db.execute(
            "SELECT * FROM launches INDEXED BY launches_by_session "
            "WHERE account = ? AND harness = ? AND session = ? "
            "AND state = 'started' AND host = ?",
            (key.account, key.harness, key.session_id, host),
        ).fetchall()
        for launch in launches:
            self._grant_to_caller(row["id"], launch["caller"], host)
            self._launch_project(launch, row)
        return self._session_row(key) or row

    @_reading
    def session_exists(self, key: SessionKey) -> bool:
        return self._session_row(key) is not None

    def write_authorized[T](
        self, key: SessionKey, host: str, scope: ReadScope, operation: Callable[[], T]
    ) -> T:
        """Check access and write in the same database transaction."""
        with self._tx():
            session = self._session_row(key)
            if session is not None and not self._can_read_row(session, host, scope):
                raise NotFound("session")
            return operation()

    def existing_authorized[T](
        self,
        key: SessionKey,
        host: str,
        scope: ReadScope,
        operation: Callable[[], T],
        audit: str | None = None,
    ) -> T:
        """Authorize and use an existing session without a purge/recreate gap.

        This runs in a write transaction. Use it for writes on an existing
        session. Audited reads use `read_authorized`, which runs on a read
        connection and queues audit rows for background commit. The database
        write lock also excludes admin processes. The process RLock alone
        cannot protect the identity of a session row.
        """
        with self._tx():
            session = self._require_session(key)
            if not self._can_read_row(session, host, scope):
                raise NotFound("session")
            try:
                result = operation()
            except Conflict as exc:
                # Capture the response state before releasing authorization.
                exc.session = self._session_state(session["id"])
                raise
            if audit is not None:
                self.audit_read(key, host, audit)
            return result

    def read_authorized[T](
        self,
        key: SessionKey,
        host: str,
        scope: ReadScope,
        operation: Callable[[], T],
        audit: str | None = None,
    ) -> T:
        """Authorize and read an existing session in one read transaction.

        `operation` must not write. The authorization and the read see the
        same snapshot, so a purge and a new session with the same key cannot
        come between them.

        With `audit`, record a read audit row on success. Outside a write
        transaction, the row is queued for background commit after the read
        connection is released, so the read does not wait for the writer
        connection.
        """
        in_writer = getattr(self._local, "db", None) is self._writer
        entry: _AuditEntry | None = None
        with self._read():
            session = self._require_session(key)
            if not self._can_read_row(session, host, scope):
                raise NotFound("session")
            result = operation()
            if audit is not None:
                entry = _AuditEntry(
                    ts=self.now(),
                    account=key.account,
                    host=host,
                    session=int(session["id"]),
                    harness=key.harness,
                    session_id=key.session_id,
                    what=audit,
                )
                if in_writer:
                    self._insert_audit_entries([entry])
                    entry = None
        if entry is not None:
            self._audit.enqueue([entry])
        return result

    def snapshot[T](self, operation: Callable[[], T]) -> T:
        """Keep filtered collection reads in one cross-process snapshot.

        `operation` must not write. It runs in a read transaction, so it does
        not stop writes.
        """
        with self._read():
            return operation()

    # --- Files ----------------------------------------------------------

    def _file_row(self, session: int, path: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM files WHERE session = ? AND path = ?", (session, path)
        ).fetchone()

    def _ensure_file(self, session: int, path: str, kind: str) -> int:
        row = self._file_row(session, path)
        if row is not None:
            if row["kind"] != kind:
                raise StoreError("wrong_kind", f"{path} is a {row['kind']}")
            return int(row["id"])
        cur = self._db.execute(
            "INSERT INTO files (session, path, kind) VALUES (?, ?, ?)",
            (session, path, kind),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    # --- Generations ----------------------------------------------------

    def _gen(self, generation: str) -> _Gen:
        row = self._db.execute(
            "SELECT * FROM generations WHERE id = ?", (generation,)
        ).fetchone()
        if row is None:
            raise NotFound("generation")
        return _gen_from_row(row)

    def _gens_of_file(self, file: int) -> list[_Gen]:
        rows = self._db.execute(
            "SELECT * FROM generations WHERE file = ? ORDER BY created, id", (file,)
        ).fetchall()
        return [_gen_from_row(r) for r in rows]

    def _gen_of_file(self, file: int, generation: str) -> _Gen | None:
        """The generation `generation` of `file`, or None. A lookup in the
        file only gives the same answer for a generation of another session
        as for an id that does not exist."""
        row = self._db.execute(
            "SELECT * FROM generations WHERE file = ? AND id = ?", (file, generation)
        ).fetchone()
        return None if row is None else _gen_from_row(row)

    def _gen_in_session(self, key: SessionKey, generation: str) -> _Gen:
        session = self._require_session(key)
        gen = self._gen(generation)
        owner = self._db.execute(
            "SELECT session FROM files WHERE id = ?", (gen.file,)
        ).fetchone()
        if owner is None or owner["session"] != session["id"]:
            raise NotFound("generation")
        return gen

    @_reading
    def generation_path(self, key: SessionKey, generation: str) -> str:
        gen = self._gen_in_session(key, generation)
        row = self._db.execute(
            "SELECT path FROM files WHERE id = ?", (gen.file,)
        ).fetchone()
        return str(row["path"])

    def create_generation(
        self,
        key: SessionKey,
        path: str,
        writer: Writer,
        cause: GenerationCause,
        parent: str | None = None,
        fork_offset: int = 0,
    ) -> GenerationInfo:
        """Create a generation of the log at `path`.

        A file's first generation has no parent and the cause `root` (or
        `fork` for the first file of a recovery fork). A later generation
        needs a parent in the same file and a fork offset that is not more
        than the parent's length. A first generation of a blob path changes
        the path to a log, and starts with the latest blob version.
        """
        with self._tx():
            session = self._ensure_session(key, writer.host)
            previous = self._file_row(session["id"], path)
            seed: bytes | None = None
            if previous is not None and previous["kind"] == "blob":
                if parent is not None or cause not in ("root", "fork"):
                    raise StoreError("bad_request", "promotion needs a root")
                seed = self.read_blob(key, path, None)
                self._db.execute(
                    "UPDATE files SET kind = 'log' WHERE id = ?", (previous["id"],)
                )
            file = self._ensure_file(session["id"], path, "log")
            existing = self._gens_of_file(file)
            if parent is None:
                if existing:
                    raise StoreError("exists", "the file already has generations")
                if cause not in ("root", "fork"):
                    raise StoreError("bad_request", "a first generation is a root")
                fork_offset = 0
            else:
                if cause not in ("rewrite", "diverge"):
                    raise StoreError("bad_request", "a fork is a rewrite or diverge")
                parent_gen = self._gen_of_file(file, parent)
                if parent_gen is None:
                    raise NotFound("parent generation")
                if not 0 <= fork_offset <= parent_gen.length:
                    raise StoreError("bad_request", "fork offset out of range")
            now = self.now()
            gen = _Gen(
                id=_new_id("g"),
                file=file,
                parent=parent,
                fork_offset=fork_offset,
                cause=cause,
                length=fork_offset,
                activity=0,
                host=writer.host,
                created=now,
                last_append=now,
            )
            self._db.execute(
                """
                INSERT INTO generations
                (id, file, parent, fork_offset, cause, length, activity, host,
                 created, last_append)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gen.id,
                    gen.file,
                    gen.parent,
                    gen.fork_offset,
                    gen.cause,
                    gen.length,
                    gen.activity,
                    gen.host,
                    gen.created,
                    gen.last_append,
                ),
            )
            if seed:
                # Keep the latest complete version active if the client stops
                # before it sends the larger file. Older versions stay blobs.
                self.append(
                    key,
                    gen.id,
                    writer,
                    0,
                    seed,
                    hashlib.sha256(seed).hexdigest(),
                    0,
                )
                gen = self._gen(gen.id)
        return self._gen_info(gen)

    def append(
        self,
        key: SessionKey,
        generation: str,
        writer: Writer,
        base_length: int,
        data: bytes,
        sha256: str,
        activity: int,
    ) -> tuple[GenerationInfo, SessionStateBody]:
        """Append `data` to a generation. See "Append protocol" in the spec.

        Raise `Conflict` if `base_length` is not the generation length and
        the request is not a retry of a stored segment.
        """
        if hashlib.sha256(data).hexdigest() != sha256:
            raise StoreError("bad_digest", "the sha256 does not match the data")
        if activity < 0:
            raise StoreError("bad_request", "activity must not be negative")
        if not data:
            raise StoreError("bad_request", "empty append")
        with self._tx():
            gen = self._gen_in_session(key, generation)
            session = self._require_session(key)
            if base_length != gen.length:
                retry = self._db.execute(
                    "SELECT 1 FROM segments WHERE generation = ? AND offset = ? "
                    "AND sha256 = ? AND length = ?",
                    (generation, base_length, sha256, len(data)),
                ).fetchone()
                if retry is not None:
                    return self._gen_info(gen), self._session_state(session["id"])
                raise Conflict(generation, gen.length)
            frame_offset, frame_length = self._framelog(generation).append(
                data, first_frame=gen.length == gen.fork_offset
            )
            now = self.now()
            self._db.execute(
                """
                INSERT INTO segments
                (generation, offset, length, sha256, activity, frame_offset,
                 frame_length, host, workspace, received)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generation,
                    base_length,
                    len(data),
                    sha256,
                    activity,
                    frame_offset,
                    frame_length,
                    writer.host,
                    writer.workspace,
                    now,
                ),
            )
            self._db.execute(
                "UPDATE generations SET length = ?, activity = activity + ?, "
                "last_append = ? WHERE id = ?",
                (base_length + len(data), activity, now, generation),
            )
            self._db.execute(
                "UPDATE sessions SET last_activity = ? WHERE id = ?",
                (now, session["id"]),
            )
            self._note_placement(session["id"], writer, gen.cause == "diverge")
            self._acquire_new_lease(session["id"], writer)
            self._update_conflict(session["id"], gen.file)
            gen = self._gen(generation)
            state = self._session_state(session["id"])
        return self._gen_info(gen), state

    @_reading
    def read_log(
        self, key: SessionKey, generation: str, start: int, end: int | None
    ) -> bytes:
        """Return bytes [start, end) of a generation, including the prefix
        that it inherits from its parents."""
        gen = self._gen_in_session(key, generation)
        if end is None or end > gen.length:
            end = gen.length
        if start < 0 or start > end:
            raise StoreError("bad_range", "invalid range")
        return b"".join(self._read_range(gen, start, end))

    def _read_range(self, gen: _Gen, start: int, end: int) -> Iterator[bytes]:
        if start >= end:
            return
        if gen.parent is not None and start < gen.fork_offset:
            parent = self._gen(gen.parent)
            yield from self._read_range(parent, start, min(end, gen.fork_offset))
            start = gen.fork_offset
            if start >= end:
                return
        # Segments are non-overlapping and ordered by offset. Find the last
        # segment that starts at or before `start` so SQLite bounds the
        # primary-key scan on `(generation, offset)` from below and above.
        first = self._db.execute(
            "SELECT offset FROM segments WHERE generation = ? AND offset <= ? "
            "ORDER BY offset DESC LIMIT 1",
            (gen.id, start),
        ).fetchone()
        lower = int(first["offset"]) if first is not None else start
        rows = self._db.execute(
            """
            SELECT offset, length, frame_offset, frame_length FROM segments
            WHERE generation = ? AND offset >= ? AND offset < ? AND offset + length > ?
            ORDER BY offset
            """,
            (gen.id, lower, end, start),
        ).fetchall()
        if not rows:
            return
        log = self._framelog(gen.id)
        spans = [(row["frame_offset"], row["frame_length"]) for row in rows]
        try:
            for row, data in zip(rows, log.read_frames(spans, MAX_BODY), strict=True):
                lo = max(start, row["offset"]) - row["offset"]
                hi = min(end, row["offset"] + row["length"]) - row["offset"]
                yield data[lo:hi]
        except FileNotFoundError:
            raise NotFound("generation") from None

    # --- Blobs ----------------------------------------------------------

    def put_blob(
        self, key: SessionKey, path: str, writer: Writer, data: bytes, sha256: str
    ) -> BlobVersion:
        """Add a blob version. If the latest version has the same content,
        return it and store nothing."""
        if hashlib.sha256(data).hexdigest() != sha256:
            raise StoreError("bad_digest", "the sha256 does not match the data")
        with self._tx():
            session = self._ensure_session(key, writer.host)
            file = self._ensure_file(session["id"], path, "blob")
            latest = self._db.execute(
                "SELECT * FROM blob_versions WHERE file = ? "
                "ORDER BY version DESC LIMIT 1",
                (file,),
            ).fetchone()
            if latest is not None and latest["sha256"] == sha256:
                return self._blob_version(latest)
            self.objects.put(data)
            version = (latest["version"] + 1) if latest is not None else 1
            self._db.execute(
                "INSERT INTO blob_versions (file, version, sha256, size, host, created) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (file, version, sha256, len(data), writer.host, self.now()),
            )
            row = self._db.execute(
                "SELECT * FROM blob_versions WHERE file = ? AND version = ?",
                (file, version),
            ).fetchone()
        return self._blob_version(row)

    @_reading
    def read_blob(self, key: SessionKey, path: str, version: int | None) -> bytes:
        session = self._require_session(key)
        file = self._file_row(session["id"], path)
        if file is None:
            raise NotFound("file")
        if version is None:
            row = self._db.execute(
                "SELECT sha256 FROM blob_versions WHERE file = ? "
                "ORDER BY version DESC LIMIT 1",
                (file["id"],),
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT sha256 FROM blob_versions WHERE file = ? AND version = ?",
                (file["id"], version),
            ).fetchone()
        if row is None:
            raise NotFound("version")
        try:
            return self.objects.get(row["sha256"], 1 << 31)
        except FileNotFoundError:
            raise NotFound("version") from None

    @staticmethod
    def _blob_version(row: sqlite3.Row) -> BlobVersion:
        return {
            "version": row["version"],
            "sha256": row["sha256"],
            "size": row["size"],
            "host": row["host"],
            "created": row["created"],
        }

    # --- Metadata -------------------------------------------------------

    def add_metadata(
        self, key: SessionKey, writer: Writer, metadata: SessionMetadata
    ) -> None:
        validate_metadata(dict(metadata))
        body = json.dumps(metadata)
        links = metadata.get("links", {})
        parent = links.get("parent")
        top_level = parent is None and "automation" not in metadata
        with self._tx():
            session = self._ensure_session(key, writer.host)
            written = self._db.execute(
                "INSERT INTO metadata_events (session, host, received, body) "
                "VALUES (?, ?, ?, ?)",
                (session["id"], writer.host, self.now(), body),
            ).lastrowid
            self._db.execute(
                "UPDATE sessions SET metadata = ?, parent = ?, origin = ?, "
                "continued_in = ?, top_level = ? WHERE id = ?",
                (
                    body,
                    parent,
                    links.get("origin"),
                    links.get("continued_in"),
                    int(top_level),
                    session["id"],
                ),
            )
            self._advance_copies("metadata_events", written)

    def _latest_metadata(self, session: int) -> SessionMetadata:
        row = self._db.execute(
            "SELECT body FROM metadata_events WHERE session = ? "
            "ORDER BY id DESC LIMIT 1",
            (session,),
        ).fetchone()
        return self._clean_metadata(row["body"] if row is not None else None)

    @staticmethod
    def _clean_metadata(body: str | None) -> SessionMetadata:
        """The metadata in the body of a metadata event, with no fields that
        are not valid."""
        if body is None:
            return {}
        metadata: dict[str, Any] = json.loads(body)
        # Old servers accepted malformed fields. Keep their events, but do
        # not let them break readers or new placements after an upgrade.
        clean: dict[str, Any] = {}
        for name, value in metadata.items():
            try:
                validate_metadata({name: value})
            except ValidationError:
                continue
            clean[name] = value
        return validate_metadata(clean)

    # --- Placements -----------------------------------------------------

    def _note_placement(self, session: int, writer: Writer, diverge: bool) -> None:
        now = self.now()
        latest = self._db.execute(
            "SELECT * FROM placements WHERE session = ? ORDER BY id DESC LIMIT 1",
            (session,),
        ).fetchone()
        if (
            latest is not None
            and latest["host"] == writer.host
            and latest["workspace"] == writer.workspace
        ):
            self._db.execute(
                "UPDATE placements SET last_seen = ? WHERE id = ?",
                (now, latest["id"]),
            )
            return
        cause: PlacementCause
        if diverge:
            cause = "diverge"
        elif latest is None:
            cause = "start"
        else:
            teleport = self._db.execute(
                "SELECT steal FROM teleports WHERE session = ? AND target_host = ? "
                "AND target_workspace = ? AND created >= ? "
                "ORDER BY created DESC LIMIT 1",
                (session, writer.host, writer.workspace, latest["first_seen"]),
            ).fetchone()
            if teleport is None:
                cause = "move"
            else:
                cause = "steal" if teleport["steal"] else "teleport"
        cwd = self._latest_metadata(session).get("cwd")
        self._db.execute(
            "INSERT INTO placements "
            "(session, host, workspace, cwd, cause, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session, writer.host, writer.workspace, cwd, cause, now, now),
        )

    def _placements(self, session: int) -> list[Placement]:
        rows = self._db.execute(
            "SELECT * FROM placements WHERE session = ? ORDER BY id", (session,)
        ).fetchall()
        return [self._placement(r) for r in rows]

    def _last_placement(self, session: int) -> Placement | None:
        row = self._db.execute(
            "SELECT * FROM placements WHERE session = ? ORDER BY id DESC LIMIT 1",
            (session,),
        ).fetchone()
        return self._placement(row) if row is not None else None

    @staticmethod
    def _placement(row: sqlite3.Row) -> Placement:
        p: Placement = {
            "host": row["host"],
            "workspace": row["workspace"],
            "cause": row["cause"],
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
        }
        if row["cwd"] is not None:
            p["cwd"] = row["cwd"]
        return p

    # --- Leases ---------------------------------------------------------

    def _acquire_new_lease(self, session: int, writer: Writer) -> None:
        """The first append of a new session acquires its lease."""
        self._db.execute(
            "UPDATE sessions SET lease_state = 'held', lease_host = ?, "
            "lease_workspace = ?, lease_since = ? "
            "WHERE id = ? AND lease_state IS NULL",
            (writer.host, writer.workspace, self.now(), session),
        )

    def surrender(
        self, key: SessionKey, host: str, reserved_for: str | None
    ) -> SessionStateBody:
        with self._tx():
            session = self._require_session(key)
            if session["lease_state"] != "held" or session["lease_host"] != host:
                raise StoreError("not_holder", "this host does not hold the lease")
            if reserved_for is None:
                self._db.execute(
                    "UPDATE sessions SET lease_state = 'free', lease_host = NULL, "
                    "lease_workspace = NULL, lease_since = ? WHERE id = ?",
                    (self.now(), session["id"]),
                )
            else:
                self._db.execute(
                    "UPDATE sessions SET lease_state = 'reserved', lease_host = ?, "
                    "lease_workspace = NULL, lease_since = ? WHERE id = ?",
                    (reserved_for, self.now(), session["id"]),
                )
            return self._session_state(session["id"])

    def teleport(
        self,
        key: SessionKey,
        writer: Writer,
        steal: bool,
        expected_revision: str | None = None,
        teleport_id: str | None = None,
    ) -> tuple[TeleportEvent, SessionStateBody]:
        """Take the lease only if the downloaded snapshot is still current.

        Legacy callers can omit the precondition during the transition.
        A supplied teleport id makes a retry after a lost response safe.
        """
        with self._tx():
            session = self._require_session(key)
            if teleport_id is not None:
                # A teleport id is unique in its session, not in the index.
                # An id that another account used is thus an unused id here.
                previous = self._db.execute(
                    "SELECT * FROM teleports WHERE session = ? AND id = ?",
                    (session["id"], teleport_id),
                ).fetchone()
                if previous is not None:
                    if (
                        previous["target_host"] != writer.host
                        or previous["target_workspace"] != writer.workspace
                    ):
                        raise StoreError("bad_request", "teleport id is already in use")
                    if session["state"] == "conflicted":
                        raise StoreError(
                            "teleport_committed_conflict",
                            "this teleport committed, but the session is now conflicted; fork it",
                        )
                    if (
                        session["lease_state"] != "held"
                        or session["lease_host"] != writer.host
                        or session["lease_workspace"] != writer.workspace
                        or session["lease_since"] != previous["created"]
                    ):
                        raise StoreError(
                            "teleport_committed_moved",
                            "the lease changed after this teleport",
                        )
                    event: TeleportEvent = {
                        "id": teleport_id,
                        "target_host": writer.host,
                        "target_workspace": writer.workspace,
                        "steal": bool(previous["steal"]),
                        "created": previous["created"],
                    }
                    if previous["source"] is not None:
                        event["source"] = json.loads(previous["source"])
                    return event, self._session_state(session["id"])
            if (
                expected_revision is not None
                and self.manifest(key)["revision"] != expected_revision
            ):
                raise StoreError(
                    "stale_snapshot", "the session changed during restore; retry"
                )
            if session["state"] == "conflicted":
                raise StoreError("conflicted", "the session is conflicted; fork it")
            lease_state = session["lease_state"]
            lease_host = session["lease_host"]
            allowed = (
                lease_state in (None, "free")
                or (lease_state in ("reserved", "held") and lease_host == writer.host)
                or steal
            )
            if not allowed:
                raise StoreError("lease_held", f"{lease_host} holds the lease")
            stolen = steal and not (
                lease_state in (None, "free") or lease_host == writer.host
            )
            now = self.now()
            latest = self._db.execute(
                "SELECT * FROM placements WHERE session = ? ORDER BY id DESC LIMIT 1",
                (session["id"],),
            ).fetchone()
            source: Placement | None = None
            if latest is not None:
                source = self._placements(session["id"])[-1]
            event: TeleportEvent = {
                "id": teleport_id or _new_id("t"),
                "target_host": writer.host,
                "target_workspace": writer.workspace,
                "steal": stolen,
                "created": now,
            }
            if source is not None:
                event["source"] = source
            self._db.execute(
                "INSERT INTO teleports "
                "(id, session, source, target_host, target_workspace, steal, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    event["id"],
                    session["id"],
                    json.dumps(source) if source is not None else None,
                    writer.host,
                    writer.workspace,
                    int(stolen),
                    now,
                ),
            )
            self._db.execute(
                "UPDATE sessions SET lease_state = 'held', lease_host = ?, "
                "lease_workspace = ?, lease_since = ? WHERE id = ?",
                (writer.host, writer.workspace, now, session["id"]),
            )
            return event, self._session_state(session["id"])

    def _lease(self, session: sqlite3.Row) -> Lease:
        state = session["lease_state"] or "free"
        lease: Lease = {
            "state": state,
            "since": session["lease_since"] or session["created"],
        }
        if session["lease_host"] is not None:
            lease["host"] = session["lease_host"]
        if session["lease_workspace"] is not None:
            lease["workspace"] = session["lease_workspace"]
        return lease

    # --- Branches and conflicts -----------------------------------------

    def _activity_after(self, gen: _Gen, offset: int, upto: int | None) -> int:
        """Activity of the segments of `gen` that have bytes in the range
        from `offset` to `upto`. A fork offset can be inside a segment, and
        the server cannot tell where in a segment the activity is. Thus a
        segment that crosses a limit of the range counts in full."""
        row = self._db.execute(
            "SELECT COALESCE(SUM(activity), 0) AS a FROM segments "
            "WHERE generation = ? AND offset + length > ? "
            "AND (? IS NULL OR offset < ?)",
            (gen.id, offset, upto, upto),
        ).fetchone()
        return int(row["a"])

    def _lineage(self, leaf: _Gen, by_id: dict[str, _Gen]) -> list[_Step]:
        """Return the path from the root to `leaf`. Each step holds a
        generation and the offset where the path leaves it (None for the
        leaf itself)."""
        path: list[_Step] = [_Step(leaf, None)]
        current = leaf
        while current.parent is not None:
            parent = by_id[current.parent]
            path.append(_Step(parent, current.fork_offset))
            current = parent
        path.reverse()
        return path

    def _branch_activity(
        self, lineage: list[_Step], after: int, seen: tuple[str, int] | None = None
    ) -> int:
        """Activity in a lineage at offsets at or after `after`. If `seen`
        is (generation, offset), the activity of that generation counts only
        at offsets at or after the larger of `after` and `offset`."""
        total = 0
        for step in lineage:
            start = after
            if seen is not None and step.gen.id == seen[0]:
                start = max(after, seen[1])
            if step.exit is not None and step.exit <= start:
                continue
            total += self._activity_after(step.gen, start, step.exit)
        return total

    @staticmethod
    def _shared_steps(a: list[_Step], b: list[_Step]) -> int:
        """The number of generations at the start of two lineages that are
        the same."""
        i = 0
        while i < min(len(a), len(b)) and a[i].gen.id == b[i].gen.id:
            i += 1
        return i

    @classmethod
    def _divergence(cls, a: list[_Step], b: list[_Step]) -> int:
        """The offset where two lineages stop sharing bytes."""
        i = cls._shared_steps(a, b)
        last_a, last_b = a[i - 1], b[i - 1]
        exits = [e for e in (last_a.exit, last_b.exit) if e is not None]
        return min(exits) if exits else last_a.gen.length

    def _rewrite_saw_parent(self, parent: _Gen, rewrite: _Gen) -> bool:
        """Return True if the host of `rewrite` had all bytes of `parent`.

        The host had them if it made the last append to `parent`, or if a
        teleport to the host came after that append. A teleport confirms a
        restore of a current snapshot.
        """
        if self._last_writer(parent) == rewrite.host:
            return True
        row = self._db.execute(
            "SELECT 1 FROM teleports t JOIN files f ON f.session = t.session "
            "WHERE f.id = ? AND t.target_host = ? AND t.created >= ? "
            "AND t.created <= ? LIMIT 1",
            (parent.file, rewrite.host, parent.last_append, rewrite.created),
        ).fetchone()
        return row is not None

    def _rewrite_seen_length(self, parent: _Gen, rewrite: _Gen) -> int:
        """Return the length of `parent` that the host of `rewrite` is known
        to have had when it created `rewrite`.

        The host had the bytes up to the end of its last append to `parent`.
        It also had all bytes of `parent` that the server received before
        the latest teleport to the host, because a teleport confirms a
        restore of a current snapshot.
        """
        teleport = self._db.execute(
            "SELECT MAX(t.created) AS created FROM teleports t "
            "JOIN files f ON f.session = t.session "
            "WHERE f.id = ? AND t.target_host = ? AND t.created <= ?",
            (parent.file, rewrite.host, rewrite.created),
        ).fetchone()["created"]
        row = self._db.execute(
            "SELECT COALESCE(MAX(offset + length), 0) AS seen FROM segments "
            "WHERE generation = ? AND received <= ? "
            "AND (host = ? OR received <= ?)",
            (parent.id, rewrite.created, rewrite.host, teleport),
        ).fetchone()
        return max(int(row["seen"]), rewrite.fork_offset)

    def _pair_activity(self, a: list[_Step], b: list[_Step]) -> int:
        """Activity of lineage `a` after it separates from lineage `b`.

        If `b` leaves the last shared generation through a `rewrite` child,
        the bytes of that generation that the host of the rewrite had do not
        count. That host saw these bytes and replaced them. Only the bytes
        that it did not see can hold work that the rewrite hides.
        """
        i = self._shared_steps(a, b)
        seen: tuple[str, int] | None = None
        if i < len(b) and b[i].gen.cause == "rewrite":
            parent = b[i - 1].gen
            seen = (parent.id, self._rewrite_seen_length(parent, b[i].gen))
        return self._branch_activity(a, self._divergence(a, b), seen)

    def _candidates(self, file: int) -> tuple[list[_Gen], dict[str, _Gen]]:
        """Return the branch tips of a log.

        A generation is a tip if it has bytes that no child inherits (or no
        children). A `rewrite` child retires a tip only if its host had all
        bytes of the tip and no append followed the child's creation. A tip
        that `recheck_conflict` found in a different tip is not a tip while
        its length is the length at that check. A generation only grows, so
        the length shows a later append also when the clock goes back.
        """
        gens = self._gens_of_file(file)
        by_id = {g.id: g for g in gens}
        children: dict[str, list[_Gen]] = {}
        for g in gens:
            if g.parent is not None:
                children.setdefault(g.parent, []).append(g)
        contained = {
            r["generation"]: (r["within"], r["length"])
            for r in self._db.execute(
                "SELECT c.generation, c.within, c.length FROM contained_tips c "
                "JOIN generations g ON g.id = c.generation WHERE g.file = ?",
                (file,),
            ).fetchall()
        }
        tips: list[_Gen] = []
        for g in gens:
            kids = children.get(g.id, [])
            if kids and g.length <= max(k.fork_offset for k in kids):
                continue
            within, length = contained.get(g.id, (None, -1))
            if within in by_id and length == g.length:
                continue
            retired = any(
                k.cause == "rewrite"
                and k.created >= g.last_append
                and self._rewrite_saw_parent(g, k)
                for k in kids
            )
            if not retired:
                tips.append(g)
        return tips, by_id

    def _last_writer(self, gen: _Gen) -> str:
        """The host of the last append to a generation. After a teleport, a
        generation can continue on a host other than the one that created
        it."""
        row = self._db.execute(
            "SELECT host FROM segments WHERE generation = ? "
            "ORDER BY offset DESC LIMIT 1",
            (gen.id,),
        ).fetchone()
        return row["host"] if row is not None else gen.host

    def _file_branches(self, file: int) -> tuple[_Gen | None, list[Branch], bool]:
        """Return (active tip, meaningful branches, conflicted) for a log."""
        tips, by_id = self._candidates(file)
        if not tips:
            return None, [], False
        lineages = {t.id: self._lineage(t, by_id) for t in tips}
        meaningful: list[tuple[_Gen, int]] = []
        scored: list[tuple[int, str, _Gen]] = []
        for t in tips:
            activity = max(
                (
                    self._pair_activity(lineages[t.id], lineages[o.id])
                    for o in tips
                    if o.id != t.id
                ),
                default=0,
            )
            is_meaningful = activity >= MEANINGFUL_ACTIVITY
            if is_meaningful:
                meaningful.append((t, activity))
            scored.append((int(is_meaningful), t.last_append, t))
        scored.sort(key=lambda s: (s[0], s[1]))
        active = scored[-1][2]
        conflicted = False
        for i, (a, _) in enumerate(meaningful):
            for b, _ in meaningful[i + 1 :]:
                la, lb = lineages[a.id], lineages[b.id]
                if (
                    self._pair_activity(la, lb) >= MEANINGFUL_ACTIVITY
                    and self._pair_activity(lb, la) >= MEANINGFUL_ACTIVITY
                ):
                    conflicted = True
        branches: list[Branch] = [
            {
                "generation": g.id,
                "host": self._last_writer(g),
                "activity": activity,
                "last_append": g.last_append,
            }
            for g, activity in meaningful
        ]
        return active, branches, conflicted

    def _update_conflict(self, session: int, file: int) -> None:
        """Mark the session conflicted if the log `file` now has two branches
        with meaningful activity. An append changes only its own file, and a
        file with one generation has one branch, so most appends skip the
        branch computation."""
        row = self._db.execute(
            "SELECT state FROM sessions WHERE id = ?", (session,)
        ).fetchone()
        if row["state"] == "conflicted":
            return
        count = self._db.execute(
            "SELECT COUNT(*) FROM generations WHERE file = ?", (file,)
        ).fetchone()[0]
        if count < 2:
            return
        _, _, conflicted = self._file_branches(file)
        if conflicted:
            self._db.execute(
                "UPDATE sessions SET state = 'conflicted', conflicted_at = ? "
                "WHERE id = ?",
                (self.now(), session),
            )

    def _same_bytes(self, a: _Gen, b: _Gen, start: int, end: int) -> bool:
        """True if the lineages of `a` and `b` hold the same bytes in the
        range from `start` to `end`."""
        for lo in range(start, end, _COMPARE_WINDOW):
            hi = min(end, lo + _COMPARE_WINDOW)
            if b"".join(self._read_range(a, lo, hi)) != b"".join(
                self._read_range(b, lo, hi)
            ):
                return False
        return True

    def _contained_tips(self, file: int) -> tuple[_Gen | None, list[_Gen], list[_Gen]]:
        """Return (active tip, the other tips whose bytes are a prefix of the
        bytes of the active tip, the other tips that are not) for a log."""
        tips, by_id = self._candidates(file)
        active, _, _ = self._file_branches(file)
        if active is None:
            return None, [], []
        lineage = self._lineage(active, by_id)
        inside: list[_Gen] = []
        outside: list[_Gen] = []
        for t in tips:
            if t.id == active.id:
                continue
            start = self._divergence(lineage, self._lineage(t, by_id))
            if t.length <= active.length and self._same_bytes(
                active, t, start, t.length
            ):
                inside.append(t)
            else:
                outside.append(t)
        return active, inside, outside

    def recheck_conflict(self, key: SessionKey, write: bool) -> dict[str, Any]:
        """Check a conflicted session again, and clear a false conflict.

        A conflicted session stays conflicted at appends. A conflict is false
        if, in each log with a conflict, the bytes of each other tip are a
        prefix of the bytes of the active tip. Then no tip holds work that
        the active branch does not have. If `write` is True, the server
        records these tips, so that they are not branches while they get no
        append, and the session becomes normal again. Return the state
        before and after, and the result for each log with a conflict.
        """
        with self._tx():
            row = self._require_session(key)
            logs: list[dict[str, Any]] = []
            found: list[tuple[str, str, int]] = []
            if row["state"] == "conflicted":
                for f in self._db.execute(
                    "SELECT id, path FROM files WHERE session = ? AND kind = 'log'",
                    (row["id"],),
                ).fetchall():
                    if not self._file_branches(f["id"])[2]:
                        continue
                    active, inside, outside = self._contained_tips(f["id"])
                    assert active is not None
                    logs.append(
                        {
                            "path": f["path"],
                            "active": active.id,
                            "contained": [t.id for t in inside],
                            "not_contained": [t.id for t in outside],
                        }
                    )
                    found.extend((t.id, active.id, t.length) for t in inside)
            before = {"state": row["state"], "conflicted_at": row["conflicted_at"]}
            after = before
            if row["state"] == "conflicted" and not any(
                log["not_contained"] for log in logs
            ):
                after = {"state": "normal", "conflicted_at": None}
            written = write and after != before
            if written:
                now = self.now()
                self._db.executemany(
                    "INSERT OR REPLACE INTO contained_tips "
                    "(generation, within, length, checked) VALUES (?, ?, ?, ?)",
                    [(gen, within, length, now) for gen, within, length in found],
                )
                self._db.execute(
                    "UPDATE sessions SET state = 'normal', conflicted_at = NULL "
                    "WHERE id = ?",
                    (row["id"],),
                )
        return {"before": before, "after": after, "logs": logs, "written": written}

    def _session_state(self, session: int) -> SessionStateBody:
        row = self._db.execute(
            "SELECT * FROM sessions WHERE id = ?", (session,)
        ).fetchone()
        return self._session_state_and_excerpt(row)[0]

    def _session_state_and_excerpt(
        self, row: sqlite3.Row
    ) -> tuple[SessionStateBody, str | None]:
        """The state body of the session `row`, and the excerpt of its latest
        status event."""
        session = int(row["id"])
        body: SessionStateBody = {"state": row["state"], "lease": self._lease(row)}
        if row["state"] == "conflicted":
            branches: list[Branch] = []
            for f in self._db.execute(
                "SELECT id FROM files WHERE session = ? AND kind = 'log'", (session,)
            ).fetchall():
                branches.extend(self._file_branches(f["id"])[1])
            body["branches"] = branches
        summary = self._request_summary(session)
        if summary is not None:
            body["requests"] = summary
        latest = self._latest_status(session)
        if latest is not None:
            body["status"] = latest[0]
        liveness = self._liveness(row)
        if liveness is not None:
            body["liveness"] = liveness
        if row["last_activity"] is not None:
            body["last_append"] = row["last_activity"]
        wake = self._pending_wake(session)
        if wake is not None:
            body["wake_request"] = wake
        return body, latest[1] if latest is not None else None

    @_reading
    def session_state(self, key: SessionKey) -> SessionStateBody:
        return self._session_state(self._require_session(key)["id"])

    # --- Projects -------------------------------------------------------

    def _graph(self, account: str) -> Graph:
        """The projects of the account, from one read of the columns in the
        index `sessions_projects`.

        A `continued-in` link gives the target the project of the session
        that names it, so the rules use the link only if the host that wrote
        the latest metadata of that session also holds the lease of the
        target, has a placement of it, or wrote metadata of it. Else a host
        could move a session of a different host with no read access to it.
        A link to a session that does not exist stays: it changes nothing
        until the session exists, and then the check applies."""
        rows = self._db.execute(
            f"""
            SELECT s.session_id, s.harness, s.status, s.top_level, s.project,
                s.origin, s.continued_in, {_CONTINUED_OK} AS continued_ok
            FROM sessions s INDEXED BY sessions_projects
            WHERE s.account = ?
            """,
            (account,),
        ).fetchall()
        latest = self._latest_root(account)
        return Graph(
            (
                Node(
                    r["harness"],
                    r["session_id"],
                    r["status"],
                    bool(r["top_level"]),
                    r["project"],
                    r["origin"],
                    r["continued_in"] if r["continued_ok"] else None,
                )
                for r in rows
            ),
            latest["session_id"] if latest is not None else None,
        )

    def _session_by_id(self, account: str, sid: str) -> sqlite3.Row | None:
        """The session of the account with the id `sid`, of any harness."""
        return self._db.execute(
            "SELECT * FROM sessions WHERE account = ? AND session_id = ? "
            "ORDER BY harness LIMIT 1",
            (account, sid),
        ).fetchone()

    def _readable_id(self, account: str, sid: str, host: str, scope: ReadScope) -> bool:
        """True if the account has a session with the id `sid` and `host`
        can read each session with that id. The rules of projects name a
        session by its id only, so a session of a different harness with
        the same id must not give access to the other one."""
        rows = self._db.execute(
            "SELECT * FROM sessions WHERE account = ? AND session_id = ?",
            (account, sid),
        ).fetchall()
        return bool(rows) and all(self._can_read_row(r, host, scope) for r in rows)

    def _ref(
        self,
        account: str,
        sid: str | None,
        host: str,
        scope: ReadScope,
        refs: dict[str, ProjectRef | None],
    ) -> ProjectRef | None:
        """The reference to the session `sid`, with its title if `host` can
        read it. None if `sid` is None or not a session of the account."""
        if sid is None:
            return None
        if sid in refs:
            return refs[sid]
        row = self._session_by_id(account, sid)
        ref: ProjectRef | None = None
        if row is not None:
            ref = {"harness": row["harness"], "session_id": sid}
            title = self._clean_metadata(row["metadata"]).get("title")
            if title and self._can_read_row(row, host, scope):
                ref["title"] = title
        refs[sid] = ref
        return ref

    def _latest_project(self, key: SessionKey) -> ProjectEvent | None:
        row = self._db.execute(
            "SELECT * FROM project_events WHERE account = ? AND harness = ? "
            "AND session_id = ? ORDER BY seq DESC LIMIT 1",
            (key.account, key.harness, key.session_id),
        ).fetchone()
        if row is None:
            return None
        event: ProjectEvent = {
            "seq": row["seq"],
            "project": row["project"],
            "source": {"kind": row["source_kind"], "host": row["source_host"]},
            "received": row["received"],
        }
        if row["note"] is not None:
            event["note"] = row["note"]
        if row["source_session"] is not None:
            event["source"]["session_id"] = row["source_session"]
        return event

    def _project_fields(
        self,
        row: sqlite3.Row,
        graph: Graph,
        host: str,
        scope: ReadScope,
        refs: dict[str, ProjectRef | None],
    ) -> dict[str, Any]:
        """The project fields of the state body of the session `row`."""
        account = row["account"]
        sid = row["session_id"]
        project, rule = graph.stored(sid)
        info: ProjectInfo = {"project": project, "rule": rule, "seq": 0}
        if row["project"] is not None:
            latest = self._latest_project(SessionKey(account, row["harness"], sid))
            if latest is not None:
                info["seq"] = latest["seq"]
                info["event"] = latest
        if sid == graph.root:
            info["root"] = True
        shown, via = graph.shown(sid)
        fields: dict[str, Any] = {
            "project": info,
            "shown_under": self._ref(account, shown, host, scope, refs),
            "under": graph.under(sid),
        }
        via_ref = self._ref(account, via, host, scope, refs)
        if via_ref is not None:
            fields["via"] = via_ref
        if row["status"] == "done":
            fields["heir"] = self._ref(account, graph.heir(sid), host, scope, refs)
        return fields

    @_reading
    def session_state_with_projects(
        self, key: SessionKey, host: str, scope: ReadScope
    ) -> SessionStateBody:
        """The state body with the project fields (the session state
        route)."""
        row = self._require_session(key)
        body = self._session_state_and_excerpt(row)[0]
        body.update(  # type: ignore[typeddict-item]
            self._project_fields(row, self._graph(key.account), host, scope, {})
        )
        return body

    def add_project(
        self, key: SessionKey, host: str, scope: ReadScope, request: ProjectRequest
    ) -> ProjectEvent:
        """Add a project event if `base_seq` is the latest seq (a move).

        The caller checks read access to the session. `host` must be able to
        read the new project. Raise `NotFound` if it cannot, `StaleProject`,
        and `StoreError` with `root` for the root session or with `cycle` if
        the move makes a cycle. The checks and the write are in one
        transaction.
        """
        with self._tx():
            self._require_session(key)
            latest = self._latest_project(key)
            current = latest["seq"] if latest is not None else 0
            if request["base_seq"] != current:
                raise StaleProject(latest)
            project = request["project"]
            if project != ROOT and not self._readable_id(
                key.account, project, host, scope
            ):
                raise NotFound("project")
            graph = self._graph(key.account)
            if graph.is_root(key.session_id):
                raise StoreError("root", "the root session has no project")
            if graph.makes_cycle(key.session_id, project):
                raise StoreError(
                    "cycle", "the session is on the path up from the new project"
                )
            return self._insert_project(
                key,
                current + 1,
                project,
                request["source_kind"],
                host,
                request.get("source_session"),
                request.get("note"),
            )

    def _insert_project(
        self,
        key: SessionKey,
        seq: int,
        project: str,
        source_kind: str,
        host: str,
        source_session: str | None,
        note: str | None,
    ) -> ProjectEvent:
        """Add project event `seq` of a session. The caller holds the
        transaction and checked that `seq` comes next."""
        self._db.execute(
            """
            INSERT INTO project_events
            (account, harness, session_id, seq, project, note, source_kind,
             source_host, source_session, received)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key.account,
                key.harness,
                key.session_id,
                seq,
                project,
                note,
                source_kind,
                host,
                source_session,
                self.now(),
            ),
        )
        self._db.execute(
            "UPDATE sessions SET project = ? "
            "WHERE account = ? AND harness = ? AND session_id = ?",
            (project, key.account, key.harness, key.session_id),
        )
        added = self._latest_project(key)
        assert added is not None
        return added

    def _latest_root(self, account: str) -> RootEvent | None:
        row = self._db.execute(
            "SELECT * FROM root_events WHERE account = ? ORDER BY seq DESC LIMIT 1",
            (account,),
        ).fetchone()
        if row is None:
            return None
        event: RootEvent = {
            "seq": row["seq"],
            "session_id": row["session_id"],
            "source": {"kind": row["source_kind"], "host": row["source_host"]},
            "received": row["received"],
        }
        if row["source_session"] is not None:
            event["source"]["session_id"] = row["source_session"]
        return event

    def _root_body(
        self, account: str, host: str, scope: ReadScope, graph: Graph
    ) -> RootBody:
        latest = self._latest_root(account)
        body: RootBody = {
            "root": self._ref(account, graph.root, host, scope, {}),
            "seq": latest["seq"] if latest is not None else 0,
        }
        if latest is not None:
            body["event"] = latest
        return body

    @_reading
    def get_root(self, account: str, host: str, scope: ReadScope) -> RootBody:
        return self._root_body(account, host, scope, self._graph(account))

    def set_root(
        self, account: str, host: str, scope: ReadScope, request: RootRequest
    ) -> RootBody:
        """Set the root pointer if `base_seq` is the latest seq. If the root
        session changes and the old root session is not `done`, also write
        `root` as its project, so that it shows under the new root session.
        Raise `NotFound` if `host` cannot read the session, and
        `StaleRoot`."""
        with self._tx():
            graph = self._graph(account)
            body = self._root_body(account, host, scope, graph)
            if request["base_seq"] != body["seq"]:
                raise StaleRoot(body)
            sid = request["session_id"]
            if not self._readable_id(account, sid, host, scope):
                raise NotFound("session")
            source_session = request.get("source_session")
            self._db.execute(
                "INSERT INTO root_events (account, seq, session_id, source_kind, "
                "source_host, source_session, received) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    account,
                    body["seq"] + 1,
                    sid,
                    request["source_kind"],
                    host,
                    source_session,
                    self.now(),
                ),
            )
            old = graph.root
            new = self._graph(account).root
            node = graph.nodes.get(old) if old is not None else None
            if old is not None and old != new and node is not None and node.open:
                key = SessionKey(account, node.harness, old)
                latest = self._latest_project(key)
                self._insert_project(
                    key,
                    (latest["seq"] if latest is not None else 0) + 1,
                    ROOT,
                    request["source_kind"],
                    host,
                    source_session,
                    f"the root session is now {sid}",
                )
            return self._root_body(account, host, scope, self._graph(account))

    def _launch_project(self, launch: sqlite3.Row, session: sqlite3.Row) -> None:
        """Write the project of a launch as the first project event of the
        session that it started, with the caller of the launch as the
        source. Do nothing if the launch has no project, if the session has
        a project event, or if the project makes a cycle."""
        fields = json.loads(launch["fields"])
        project = fields.get("project")
        if not isinstance(project, str) or session["project"] is not None:
            return
        key = SessionKey(session["account"], session["harness"], session["session_id"])
        if self._latest_project(key) is not None:
            return
        graph = self._graph(key.account)
        if graph.is_root(key.session_id) or graph.makes_cycle(key.session_id, project):
            log.warning("%s: launch project %s not written", key.session_id, project)
            return
        origin = fields.get("origin")
        self._insert_project(
            key,
            1,
            project,
            "agent" if origin else "user",
            launch["caller"],
            origin,
            None,
        )

    # --- Attention requests ----------------------------------------------

    def _request_summary(self, session: int) -> RequestSummary | None:
        row = self._db.execute(
            """
            SELECT count(*) AS outstanding, sum(urgent) AS urgent,
                   sum(blocked) AS blocked, sum(kind = 'question') AS questions,
                   sum(kind = 'action') AS actions, sum(kind = 'notice') AS notices,
                   min(created) AS oldest,
                   min(created) FILTER (WHERE urgent) AS oldest_urgent,
                   min(created) FILTER (WHERE blocked) AS oldest_blocked
            FROM request_events
            WHERE session = ? AND current = 1 AND state IN ('open', 'acknowledged')
            """,
            (session,),
        ).fetchone()
        if not row["outstanding"]:
            return None
        return {k: v for k, v in dict(row).items() if v is not None}

    @staticmethod
    def _request_event(row: sqlite3.Row) -> RequestEvent:
        event = json.loads(row["body"])
        event["details"] = json.loads(row["definition"])["details"]
        for key in ("revision", "created", "received", "host", "state", "delivery"):
            if row[key] is not None:
                event[key] = row[key]
        return event

    @_reading
    def requests(self, key: SessionKey, view: str, after: int) -> RequestPage:
        """Page through current requests, all events, or replies due for delivery."""
        where = {
            "open": "AND e.current = 1 AND e.state IN ('open', 'acknowledged')",
            "history": "",
            "pending": "AND e.delivery = 'pending'",
        }[view]
        rows = self._db.execute(
            _REQUEST_SELECT
            + f" WHERE e.session = ? AND e.seq > ? {where} ORDER BY e.seq LIMIT 51",
            (self._require_session(key)["id"], after),
        ).fetchall()
        page: RequestPage = {"requests": [self._request_event(r) for r in rows[:50]]}
        if len(rows) > 50:
            page["next"] = rows[49]["seq"]
        return page

    def change_request(
        self, key: SessionKey, host: str, change: RequestChange
    ) -> RequestEvent:
        """The access check, revision check, update and pending reply commit together."""
        with self._tx():
            row = self._require_session(key)
            return self._change_request(row, host, change)

    def _change_request(
        self, session: sqlite3.Row, host: str, change: RequestChange
    ) -> RequestEvent:
        sid = session["id"]
        rid = change["request_id"]
        op = change["operation"]
        body = json.dumps(change, sort_keys=True, ensure_ascii=False)
        previous = self._db.execute(
            _REQUEST_SELECT + " WHERE e.session = ? AND e.event_id = ?",
            (sid, change["event_id"]),
        ).fetchone()
        if previous is not None:
            if previous["body"] != body:
                raise StoreError(
                    "request_used", "event id already used for a different change"
                )
            return self._request_event(previous)

        current = self._db.execute(
            _REQUEST_SELECT
            + " WHERE e.session = ? AND e.request_id = ? AND e.current = 1",
            (sid, rid),
        ).fetchone()
        seq = self._db.execute(
            "SELECT coalesce(max(seq), 0) + 1 FROM request_events WHERE session = ?",
            (sid,),
        ).fetchone()[0]
        now = self.now()
        state = "open"
        if op == "create":
            if session["status"] == "done":
                raise StoreError("session_done", "reopen the session first")
            created = now
            details = change["details"]
            details_seq = seq
        else:
            if current is None:
                raise NotFound("request")
            if current["revision"] != change["base_revision"]:
                raise StoreError("stale_request", "read the request again")
            if current["state"] not in ("open", "acknowledged"):
                raise StoreError("request_closed", "request already closed")
            created = current["created"]
            event = self._request_event(current)
            details = event["details"]
            details_seq = current["details_seq"]
            state = _request_transition(event, change)
            if op == "amend":
                details = change["details"]
                details_seq = seq
            self._db.execute(
                "UPDATE request_events SET current = 0 WHERE session = ? AND seq = ?",
                (sid, current["seq"]),
            )
        self._db.execute(
            """
            INSERT INTO request_events
            (session, seq, event_id, request_id, revision, body, details_seq,
             host, received, created, state, kind, urgent, blocked, current, delivery)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                sid,
                seq,
                change["event_id"],
                rid,
                change["base_revision"] + 1,
                body,
                details_seq,
                host,
                now,
                created,
                state,
                details["kind"],
                state == "open" and details["priority"] == "urgent",
                "blocks" in details,
                "pending" if op in RESPONSE_OPERATIONS else None,
            ),
        )
        return self._request_event(
            self._db.execute(
                _REQUEST_SELECT + " WHERE e.session = ? AND e.seq = ?", (sid, seq)
            ).fetchone()
        )

    def _withdraw_requests(self, session: int, host: str) -> None:
        # A concurrent answer either committed first or will fail its
        # revision check. Leave pending replies in the history.
        outstanding = self._db.execute(
            "SELECT request_id, revision FROM request_events "
            "WHERE session = ? AND current = 1 AND state IN ('open', 'acknowledged')",
            (session,),
        ).fetchall()
        if outstanding:
            row = self._db.execute(
                "SELECT * FROM sessions WHERE id = ?", (session,)
            ).fetchone()
            for item in outstanding:
                self._change_request(
                    row,
                    host,
                    {
                        "event_id": uuid.uuid4().hex,
                        "operation": "withdraw",
                        "request_id": item["request_id"],
                        "base_revision": item["revision"],
                        "text": "Session marked done",
                    },
                )

    # --- Status and liveness --------------------------------------------

    def _latest_status(self, session: int) -> tuple[StatusEvent, str | None] | None:
        """The latest status event of a session, and its excerpt."""
        row = self._db.execute(
            "SELECT * FROM status_events WHERE session = ? ORDER BY seq DESC LIMIT 1",
            (session,),
        ).fetchone()
        if row is None:
            return None
        event: StatusEvent = {
            "seq": row["seq"],
            "status": row["status"],
            "source": {"kind": row["source_kind"], "host": row["source_host"]},
            "explicit": bool(row["explicit"]),
            "received": row["received"],
        }
        if row["reason"] is not None:
            event["reason"] = row["reason"]
        if row["wake"] is not None:
            event["wake"] = row["wake"]
        if row["note"] is not None:
            event["note"] = row["note"]
        if row["source_session"] is not None:
            event["source"]["session_id"] = row["source_session"]
        return event, row["excerpt"]

    def add_status(
        self, key: SessionKey, host: str, request: StatusRequest
    ) -> StatusEvent:
        """Add a status event if `base_seq` is the latest seq.

        The caller checks read access. A sequence number, not the status
        value, is the base, so that a writer that saw an earlier `done` cannot
        replace a later `done`.
        """
        with self._tx():
            session = self._require_session(key)["id"]
            latest = self._latest_status(session)
            current = latest[0]["seq"] if latest is not None else 0
            if request["base_seq"] != current:
                raise StaleStatus(latest[0] if latest is not None else None)
            return self._insert_status(session, current + 1, host, request)

    def _insert_status(
        self, session: int, seq: int, host: str, request: StatusRequest
    ) -> StatusEvent:
        """Add status event `seq` of a session. The caller holds the
        transaction and checked that `seq` comes next."""
        written = self._db.execute(
            """
            INSERT INTO status_events
            (session, seq, status, reason, wake, note, excerpt, source_kind,
             source_host, source_session, explicit, received)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session,
                seq,
                request["status"],
                request.get("reason"),
                request.get("wake"),
                request.get("note"),
                request.get("excerpt"),
                request["source_kind"],
                host,
                request.get("source_session"),
                int(request["explicit"]),
                self.now(),
            ),
        ).lastrowid
        self._db.execute(
            "UPDATE sessions SET status = ? WHERE id = ?",
            (request["status"], session),
        )
        if request["status"] == "done":
            self._withdraw_requests(session, host)
        self._advance_copies("status_events", written)
        added = self._latest_status(session)
        assert added is not None
        return added[0]

    def heartbeat(
        self, account: str, host: str, scope: ReadScope, request: HeartbeatRequest
    ) -> HeartbeatResponse:
        """Record the sessions that run on `host` now, for the heartbeat's
        source (one harness config directory of the host).

        The store skips a listed session that does not exist or that the host
        cannot read, with no error, so that a heartbeat is not an existence
        oracle.
        """
        source = request.get("source", "")
        with self._tx():
            now = self.now()
            previous = self._db.execute(
                "SELECT * FROM host_heartbeats "
                "WHERE account = ? AND host = ? AND source = ?",
                (account, host, source),
            ).fetchone()
            recorded = 0
            for item in request["sessions"]:
                session = self._session_row(
                    SessionKey(account, item["harness"], item["session_id"])
                )
                if session is None or not self._can_read_row(session, host, scope):
                    continue
                row = self._db.execute(
                    "SELECT * FROM session_liveness "
                    "WHERE session = ? AND host = ? AND source = ?",
                    (session["id"], host, source),
                ).fetchone()
                # The run continues if the previous heartbeat of the source
                # listed the session. A gap does not end the run: the process
                # can continue while the host cannot reach the server. A new
                # run ends a pending wake request.
                continued = (
                    row is not None
                    and previous is not None
                    and row["last_listed"] >= previous["received"]
                )
                run_started = row["run_started"] if continued else now
                # `first_listed` is the `since` of a live session. It starts
                # again also after a gap.
                first = now
                if continued and not self._expired(previous, now):
                    first = row["first_listed"]
                self._db.execute(
                    """
                    INSERT INTO session_liveness
                    (session, host, source, first_listed, last_listed, run_started)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (session, host, source) DO UPDATE SET
                        first_listed = excluded.first_listed,
                        last_listed = excluded.last_listed,
                        run_started = excluded.run_started
                    """,
                    (session["id"], host, source, first, now, run_started),
                )
                recorded += 1
            unclosed: list[UnclosedSession] = []
            for item in request.get("unclosed", []):
                session = self._session_row(
                    SessionKey(account, item["harness"], item["session_id"])
                )
                if session is None or not self._can_read_row(session, host, scope):
                    continue
                unclosed.append(item)
                # A job can stop before any heartbeat lists it. Then the host
                # has no liveness row for it, and `close_blocked` would not
                # show. Record it as stopped at its last activity. The row
                # has no run start: no heartbeat saw the run, and an append
                # after a wake must not end the wake. A later listing starts
                # a run, because this heartbeat does not list the session.
                since = session["last_activity"] or session["created"]
                if since < now:
                    self._db.execute(
                        """
                        INSERT INTO session_liveness
                        (session, host, source, first_listed, last_listed)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT (session, host, source) DO NOTHING
                        """,
                        (session["id"], host, source, since, since),
                    )
            # The wake and launch marks. The heartbeats of the hooks do not
            # send `wakes`, and they must not clear the marks of the launcher
            # of the same source. A launcher that stops clears them. A
            # launcher that acts on wakes and not on launches clears the
            # launch mark. The harnesses go with the marks.
            final = request.get("final", False)
            wakes = request.get("wakes", False) and not final
            launches = request.get("launches", False) and not final
            self._db.execute(
                """
                INSERT INTO host_heartbeats
                (account, host, source, received, interval, final, unclosed,
                 wakes_received, wakes_interval,
                 launches_received, launches_interval, harnesses)
                VALUES (:account, :host, :source, :now, :interval, :final,
                        :unclosed, :wakes_received, :wakes_interval,
                        :launches_received, :launches_interval, :harnesses)
                ON CONFLICT (account, host, source) DO UPDATE SET
                    received = excluded.received,
                    interval = excluded.interval,
                    final = excluded.final,
                    unclosed = excluded.unclosed,
                    wakes_received = CASE WHEN :set_mark
                        THEN excluded.wakes_received ELSE wakes_received END,
                    wakes_interval = CASE WHEN :set_mark
                        THEN excluded.wakes_interval ELSE wakes_interval END,
                    launches_received = CASE WHEN :set_launch_mark
                        THEN excluded.launches_received
                        ELSE launches_received END,
                    launches_interval = CASE WHEN :set_launch_mark
                        THEN excluded.launches_interval
                        ELSE launches_interval END,
                    harnesses = CASE WHEN :set_launch_mark
                        THEN excluded.harnesses ELSE harnesses END
                """,
                {
                    "account": account,
                    "host": host,
                    "source": source,
                    "now": now,
                    "interval": request["interval"],
                    "final": int(final),
                    "unclosed": json.dumps(unclosed),
                    "wakes_received": now if wakes else None,
                    "wakes_interval": request["interval"] if wakes else None,
                    "set_mark": int(wakes or final),
                    "launches_received": now if launches else None,
                    "launches_interval": request["interval"] if launches else None,
                    "set_launch_mark": int(wakes or launches or final),
                    "harnesses": (
                        json.dumps(request["harnesses"])
                        if "harnesses" in request
                        else None
                    ),
                },
            )
            return {"received": now, "recorded": recorded}

    @staticmethod
    def _expired(heartbeat: sqlite3.Row, now: str) -> bool:
        return _past_expiry(heartbeat["received"], heartbeat["interval"], now)

    def _liveness(self, session: sqlite3.Row) -> Liveness | None:
        # Each row has the heartbeat of its host and source (config
        # directory). Only that heartbeat can say that the copy stopped,
        # because the other sources of the host do not list it.
        rows = self._db.execute(
            "SELECT l.host, l.first_listed, l.last_listed, "
            "h.received, h.interval, h.unclosed "
            "FROM session_liveness AS l LEFT JOIN host_heartbeats AS h "
            "ON h.account = ? AND h.host = l.host AND h.source = l.source "
            "WHERE l.session = ? ORDER BY l.last_listed DESC",
            (session["account"], session["id"]),
        ).fetchall()
        if not rows:
            return None
        now = self.now()
        liveness: Liveness
        # A copy can stop on one host while a copy on a different host still
        # runs. Thus a heartbeat that lists the session and has not expired
        # makes it live, whichever copy listed it last.
        for row in rows:
            if (
                row["received"] is not None
                and row["received"] <= row["last_listed"]
                and not self._expired(row, now)
            ):
                liveness = {
                    "state": "live",
                    "host": row["host"],
                    "since": row["first_listed"],
                }
                return self._close_blocked(session, row, liveness)
        row = rows[0]
        if row["received"] is None:
            return None
        if row["received"] > row["last_listed"]:
            # A newer heartbeat of the source did not list the session.
            liveness = {
                "state": "stopped",
                "host": row["host"],
                "since": row["last_listed"],
            }
        else:
            liveness = {
                "state": "unknown",
                "host": row["host"],
                "since": row["received"],
            }
        return self._close_blocked(session, row, liveness)

    @staticmethod
    def _close_blocked(
        session: sqlite3.Row, heartbeat: sqlite3.Row, liveness: Liveness
    ) -> Liveness:
        for item in json.loads(heartbeat["unclosed"]):
            if (
                item["harness"] == session["harness"]
                and item["session_id"] == session["session_id"]
            ):
                liveness["close_blocked"] = item["reason"]
        return liveness

    # --- Wakes ----------------------------------------------------------

    def _pending_wake(self, session: int) -> WakeRequest | None:
        row = self._db.execute(
            "SELECT w.received, w.count FROM wake_requests w "
            "JOIN sessions s ON s.id = w.session "
            f"WHERE w.session = ? AND {_WAKE_PENDING}",
            (session,),
        ).fetchone()
        if row is None:
            return None
        return {"received": row["received"], "count": row["count"]}

    def _acts_on_wakes(self, account: str, host: str, harness: str, now: str) -> bool:
        """True if a launcher that acts on wakes of `harness` runs on `host`:
        a heartbeat of a source of the host with `wakes: true` and with the
        harness in its `harnesses` has not expired."""
        rows = self._db.execute(
            "SELECT wakes_received, wakes_interval, harnesses FROM host_heartbeats "
            "WHERE account = ? AND host = ? AND wakes_received IS NOT NULL",
            (account, host),
        ).fetchall()
        return any(
            not _past_expiry(r["wakes_received"], r["wakes_interval"], now)
            and harness in _harnesses(r)
            for r in rows
        )

    def wake(
        self,
        key: SessionKey,
        count: int,
        reopen: WakeReopen | None = None,
        host: str = "",
    ) -> WakeVerdict:
        """Record a wake request for the session, and return the verdict.

        With `reopen`, a `done` session first gets an explicit `ready` from
        the session `reopen["by"]`, written as `host`; the caller checks the
        `reopen` scope. Raise `NotFound` if the session does not exist. Raise
        `SessionDone`, or `StoreError` with `lease_free`, if its state refuses
        the wake; a refused wake writes nothing. This method does not check
        read access. A wake credential can wake each session of its account.
        """
        with self._tx():
            session = self._require_session(key)
            latest = self._latest_status(session["id"])
            if latest is not None and latest[0]["status"] == "done":
                if reopen is None:
                    raise SessionDone(latest[0].get("note"))
                self._insert_status(
                    session["id"],
                    latest[0]["seq"] + 1,
                    host,
                    {
                        "status": "ready",
                        "reason": "idle",
                        "note": REOPEN_NOTE_PREFIX + reopen["reason"],
                        "source_kind": "agent",
                        "source_session": reopen["by"],
                        "explicit": True,
                        "base_seq": latest[0]["seq"],
                    },
                )
            lease = self._lease(session)
            if lease["state"] == "free":
                raise StoreError("lease_free", "no host holds the session")
            now = self.now()
            self._db.execute(
                """
                INSERT INTO wake_requests (session, received, count)
                VALUES (?, ?, ?)
                ON CONFLICT (session) DO UPDATE SET
                    received = excluded.received,
                    count = excluded.count
                """,
                (session["id"], now, count),
            )
            # A live session also gets the request: its liveness can be one
            # heartbeat old.
            liveness = self._liveness(session)
            if liveness is not None and liveness["state"] == "live":
                return "live"
            if lease["state"] == "held" and self._acts_on_wakes(
                key.account, session["lease_host"], key.harness, now
            ):
                return "waking"
            return "queued"

    @_reading
    def status_counts(self, key: SessionKey) -> dict[str, int]:
        """The numbers of status events and liveness rows of a session."""
        session = self._require_session(key)["id"]
        return {
            name: self._db.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE session = ?", (session,)
            ).fetchone()["n"]
            for name, table in (
                ("status_events", "status_events"),
                ("liveness", "session_liveness"),
            )
        }

    # --- Launches -------------------------------------------------------

    def _acts_on_launches(
        self, account: str, host: str, harness: str, now: str
    ) -> bool:
        """True if a launcher that acts on launches of `harness` runs on
        `host`: a heartbeat of a source of the host with `launches: true` and
        with the harness in its `harnesses` has not expired."""
        rows = self._db.execute(
            "SELECT launches_received, launches_interval, harnesses "
            "FROM host_heartbeats "
            "WHERE account = ? AND host = ? AND launches_received IS NOT NULL",
            (account, host),
        ).fetchall()
        return any(
            not _past_expiry(r["launches_received"], r["launches_interval"], now)
            and harness in _harnesses(r)
            for r in rows
        )

    @staticmethod
    def _claim_expired(row: sqlite3.Row, now: str) -> bool:
        return (
            row["state"] == "claimed"
            and _parse_iso(now) - _parse_iso(row["claimed"]) >= LAUNCH_CLAIM_TIMEOUT
        )

    def _launch_body(self, row: sqlite3.Row, now: str, prompt: bool) -> Launch:
        """The launch in `row`. A claim that expired shows as a failure also
        before a write records it. With `prompt`, the body has the prompt if
        the store still keeps it."""
        state, reason, updated = row["state"], row["reason"], row["updated"]
        if self._claim_expired(row, now):
            state, reason = "failed", NO_SESSION_REPORTED
            updated = _iso(_parse_iso(row["claimed"]) + LAUNCH_CLAIM_TIMEOUT)
        body: dict[str, Any] = {
            "launch": row["id"],
            "harness": row["harness"],
            "host": row["host"],
            "state": state,
            "caller": row["caller"],
            "created": row["created"],
            "updated": updated,
            **json.loads(row["fields"]),
        }
        if prompt and state in ("pending", "claimed") and row["prompt"] is not None:
            body["prompt"] = row["prompt"]
        if state == "started":
            body["session"] = row["session"]
        if state == "failed":
            body["reason"] = reason
        return body  # type: ignore[return-value]

    def _expire_claims(self, now: str) -> int:
        """`expire_launch_claims` in the current write transaction."""
        cutoff = _iso(_parse_iso(now) - LAUNCH_CLAIM_TIMEOUT)
        rows = self._db.execute(
            "SELECT id, account, harness, claimed FROM launches "
            "WHERE state = 'claimed' AND claimed <= ?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            self._db.execute(
                "UPDATE launches SET state = 'failed', reason = ?, prompt = NULL, "
                "updated = ? WHERE id = ?",
                (
                    NO_SESSION_REPORTED,
                    _iso(_parse_iso(row["claimed"]) + LAUNCH_CLAIM_TIMEOUT),
                    row["id"],
                ),
            )
            log.info(
                "launch %s/%s/%s failed: %s",
                row["account"],
                row["harness"],
                row["id"],
                NO_SESSION_REPORTED,
            )
        return len(rows)

    def expire_launch_claims(self) -> int:
        """Record the failure of each claim that expired, and delete its
        prompt. Return the number of such claims. The server calls this
        periodically, so that a prompt does not stay when no request comes
        for the launch."""
        with self._tx():
            return self._expire_claims(self.now())

    def _has_session_id(self, account: str, session_id: str) -> bool:
        """True if the account has a session with this id, of any harness."""
        row = self._db.execute(
            "SELECT 1 FROM sessions WHERE account = ? AND session_id = ? LIMIT 1",
            (account, session_id),
        ).fetchone()
        return row is not None

    def launch(
        self, account: str, harness: str, caller: str, request: LaunchRequest
    ) -> LaunchResponse:
        """Record a launch from the host `caller`, and return its id and the
        verdict.

        A request id that the store keeps gives the first response again if
        the harness and all fields are the same, and records nothing. Raise
        `StoreError` with `request_used` if they differ, with `bad_request`
        if the parent, the origin or the project is not a session of the
        account, and `NotFound` if the host is not registered. This method
        does not check read access: the caller can name each session of its
        account as the parent, the origin or the project. The origin already
        gives the new session a project with no check.
        """
        known = {k: v for k, v in request.items() if k != "request"}
        digest = hashlib.sha256(
            json.dumps(
                {"harness": harness, **known}, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        fields = {k: v for k, v in known.items() if k not in ("host", "prompt")}
        with self._tx():
            now = self.now()
            self._expire_claims(now)
            request_id = request.get("request")
            if request_id is not None:
                row = self._db.execute(
                    "SELECT id, request_sha256, verdict FROM launches "
                    "WHERE account = ? AND request = ? AND created > ? "
                    "ORDER BY created DESC LIMIT 1",
                    (account, request_id, _iso(_parse_iso(now) - LAUNCH_REQUEST_TTL)),
                ).fetchone()
                if row is not None:
                    if row["request_sha256"] != digest:
                        raise StoreError("request_used", "request id used")
                    return {"launch": row["id"], "verdict": row["verdict"]}
            for link in ("parent", "origin"):
                sid = request.get(link)
                # A link can name a session of a different harness: for
                # example, an agy session that a Claude Code session started.
                if sid is not None and not self._has_session_id(account, sid):
                    raise StoreError(
                        "bad_request", f"{link} is not a session in the account"
                    )
            project = request.get("project")
            if (
                project is not None
                and project != ROOT
                and not self._has_session_id(account, project)
            ):
                raise StoreError(
                    "bad_request", "project is not a session in the account"
                )
            host = request["host"]
            if self.get_host(account, host) is None:
                raise NotFound("no such host")
            verdict: LaunchVerdict = (
                "starting"
                if self._acts_on_launches(account, host, harness, now)
                else "queued"
            )
            launch_id = _new_id("l")
            self._db.execute(
                """
                INSERT INTO launches
                (id, account, harness, host, caller, fields, prompt, request,
                 request_sha256, verdict, state, created, updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    launch_id,
                    account,
                    harness,
                    host,
                    caller,
                    json.dumps(fields),
                    request["prompt"],
                    request_id,
                    digest,
                    verdict,
                    now,
                    now,
                ),
            )
            return {"launch": launch_id, "verdict": verdict}

    def _launch_row(
        self, account: str, harness: str, launch: str, host: str | None = None
    ) -> sqlite3.Row:
        """The launch of the account and harness. With `host`, only a launch
        for that host. Raise `NotFound` if there is none, so that a launch of
        another account or host is not shown to exist."""
        row = self._db.execute(
            "SELECT * FROM launches WHERE id = ? AND account = ? AND harness = ?",
            (launch, account, harness),
        ).fetchone()
        if row is None or (host is not None and row["host"] != host):
            raise NotFound("launch")
        return row

    def get_launch(self, account: str, harness: str, launch: str) -> Launch:
        """A launch, without its prompt. If the claim of the launch expired,
        first record the failure, so that the prompt is deleted."""
        with self._read():
            row = self._launch_row(account, harness, launch)
            if not self._claim_expired(row, self.now()):
                return self._launch_body(row, self.now(), False)
        self.expire_launch_claims()
        with self._read():
            row = self._launch_row(account, harness, launch)
            return self._launch_body(row, self.now(), False)

    @_reading
    def pending_launches(
        self, account: str, harness: str, host: str, limit: int = MAX_PENDING_LAUNCHES
    ) -> list[Launch]:
        """The pending launches for `host`, with their prompts, oldest
        first."""
        now = self.now()
        rows = self._db.execute(
            "SELECT * FROM launches "
            "WHERE account = ? AND harness = ? AND host = ? AND state = 'pending' "
            "ORDER BY created, id LIMIT ?",
            (account, harness, host, limit),
        ).fetchall()
        return [self._launch_body(r, now, True) for r in rows]

    def _change_launch(
        self,
        account: str,
        harness: str,
        launch: str,
        host: str | None,
        change: Callable[[sqlite3.Row, str], dict[str, Any] | None],
    ) -> Launch:
        """Apply `change` to a launch in one write transaction. `change` gets
        the row and the time. It returns the columns to set, or None for no
        change, or raises `StoreError`. The result has the prompt if `host`
        is given (a launcher's route)."""
        with self._tx():
            now = self.now()
            self._expire_claims(now)
            row = self._launch_row(account, harness, launch, host)
            columns = change(row, now)
            if columns is not None:
                columns["updated"] = now
                assignments = ", ".join(f"{name} = ?" for name in columns)
                self._db.execute(
                    f"UPDATE launches SET {assignments} WHERE id = ?",
                    (*columns.values(), row["id"]),
                )
                row = self._launch_row(account, harness, launch, host)
            return self._launch_body(row, now, host is not None)

    def claim_launch(
        self, account: str, harness: str, host: str, launch: str
    ) -> Launch:
        def change(row: sqlite3.Row, now: str) -> dict[str, Any]:
            if row["state"] != "pending":
                raise StoreError("launch_state", f"launch is {row['state']}")
            return {"state": "claimed", "claimed": now}

        return self._change_launch(account, harness, launch, host, change)

    def link_launch(
        self, account: str, harness: str, host: str, launch: str, session: str
    ) -> Launch:
        """Link a session to a `claimed` launch for `host`. The first link
        stays: a link of the same session again changes nothing, and a link
        of another session is refused. A launch that failed because no
        session was reported accepts a late link.

        A link grants the session to the caller of the launch, if the session
        exists and `host` can read it by the `own` rules. Else the first
        upload of the session by `host` records the grant."""

        def change(row: sqlite3.Row, now: str) -> dict[str, Any] | None:
            if row["state"] == "started":
                if row["session"] == session:
                    self._grant_linked(row, session)
                    return None
                raise StoreError("launch_state", "launch is linked to another session")
            late = row["state"] == "failed" and row["reason"] == NO_SESSION_REPORTED
            if row["state"] != "claimed" and not late:
                raise StoreError("launch_state", f"launch is {row['state']}")
            self._grant_linked(row, session)
            return {
                "state": "started",
                "session": session,
                "reason": None,
                "prompt": None,
            }

        return self._change_launch(account, harness, launch, host, change)

    def _grant_linked(self, launch: sqlite3.Row, session: str) -> None:
        """Grant `session` to the caller of `launch`. The launch's host must
        be able to read the session by the `own` rules, so that a link
        cannot give the caller a session of a different host."""
        row = self._session_row(
            SessionKey(launch["account"], launch["harness"], session)
        )
        if row is None or not self._can_read_row(row, launch["host"], "own"):
            return
        self._launch_project(launch, row)
        if launch["caller"] == launch["host"]:
            return
        self._grant_to_caller(row["id"], launch["caller"], launch["host"])

    def _grant_to_caller(self, session: int, caller: str, host: str) -> None:
        """Grant the session row `session` to the caller of a launch for
        `host`. A host can read its own sessions, so it gets no grant."""
        if caller == host:
            return
        self._db.execute(
            "INSERT INTO grants (session, host, granted_by, created) "
            "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (session, caller, host, self.now()),
        )

    def fail_launch(
        self, account: str, harness: str, host: str, launch: str, reason: str
    ) -> Launch:
        def change(row: sqlite3.Row, now: str) -> dict[str, Any]:
            if row["state"] != "claimed":
                raise StoreError("launch_state", f"launch is {row['state']}")
            return {"state": "failed", "reason": reason, "prompt": None}

        return self._change_launch(account, harness, launch, host, change)

    def cancel_launch(self, account: str, harness: str, launch: str) -> Launch:
        """Change a `pending` launch to `cancelled`, and delete its prompt."""

        def change(row: sqlite3.Row, now: str) -> dict[str, Any]:
            if row["state"] != "pending":
                raise StoreError("launch_state", f"launch is {row['state']}")
            return {"state": "cancelled", "prompt": None}

        return self._change_launch(account, harness, launch, None, change)

    # --- Forks ----------------------------------------------------------

    def create_fork(
        self, key: SessionKey, generation: str, offset: int, host: str | None = None
    ) -> ForkEvent:
        """Record a recovery fork of `generation` up to `offset`.

        The new session has no files yet. The client uploads the forked copy
        as the first generation of each file, with the cause `fork`.
        """
        with self._tx():
            session = self._require_session(key)
            gen = self._gen(generation)
            file = self._db.execute(
                "SELECT session FROM files WHERE id = ?", (gen.file,)
            ).fetchone()
            if file is None or file["session"] != session["id"]:
                raise NotFound("generation")
            if not 0 <= offset <= gen.length:
                raise StoreError("bad_request", "offset out of range")
            new_id = str(uuid.uuid4())
            now = self.now()
            self._db.execute(
                "INSERT INTO sessions (account, harness, session_id, created, "
                "forked_from_session, forked_from_generation, forked_from_offset) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    key.account,
                    key.harness,
                    new_id,
                    now,
                    key.session_id,
                    generation,
                    offset,
                ),
            )
            if host is not None:
                # A fork belongs to its creator even before its first upload.
                self._db.execute(
                    "UPDATE sessions SET lease_state = 'held', lease_host = ?, "
                    "lease_since = ? WHERE account = ? AND harness = ? AND session_id = ?",
                    (host, now, key.account, key.harness, new_id),
                )
        return {
            "session_id": new_id,
            "source_generation": generation,
            "source_offset": offset,
            "created": now,
        }

    # --- Grants and read access -----------------------------------------

    def grant(self, key: SessionKey, host: str, granted_by: str) -> None:
        with self._tx():
            session = self._require_session(key)
            self._db.execute(
                "INSERT INTO grants (session, host, granted_by, created) "
                "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (session["id"], host, granted_by, self.now()),
            )

    @_reading
    def can_read(self, key: SessionKey, host: str, scope: ReadScope) -> bool:
        session = self._session_row(key)
        if session is None:
            return False
        return self._can_read_row(session, host, scope)

    def _can_read_row(self, session: sqlite3.Row, host: str, scope: ReadScope) -> bool:
        """See "Scopes" in the spec. `_READABLE` has the rules, so that the
        session list applies the same rules in SQL."""
        if scope == "all":
            return True
        row = self._db.execute(
            f"SELECT EXISTS (SELECT 1 FROM sessions s WHERE s.id = :id AND {_READABLE})",
            {"id": session["id"], "host": host, "granted": int(scope == "granted")},
        ).fetchone()
        return bool(row[0])

    def _insert_audit_entries(self, entries: Sequence[_AuditEntry]) -> None:
        self._db.executemany(
            "INSERT INTO read_audit "
            "(ts, account, host, session, harness, session_id, what) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    e.ts,
                    e.account,
                    e.host,
                    e.session,
                    e.harness,
                    e.session_id,
                    e.what,
                )
                for e in entries
            ],
        )

    def _write_audit_batch(self, entries: Sequence[_AuditEntry]) -> None:
        with self._tx():
            self._insert_audit_entries(entries)

    def audit_read(self, key: SessionKey, host: str, what: str) -> None:
        with self._tx():
            session = self._session_row(key)
            if session is None:
                return
            self._insert_audit_entries(
                [
                    _AuditEntry(
                        ts=self.now(),
                        account=key.account,
                        host=host,
                        session=int(session["id"]),
                        harness=key.harness,
                        session_id=key.session_id,
                        what=what,
                    )
                ]
            )

    def audit_reads(self, keys: Sequence[SessionKey], host: str, what: str) -> None:
        """Queue a read audit row for each session of `keys`.

        Outside a write transaction, this looks up the sessions on a read
        connection and queues the rows for background commit, so the caller
        does not wait for the writer connection.
        """
        if not keys:
            return
        in_writer = getattr(self._local, "db", None) is self._writer
        entries: list[_AuditEntry] = []
        with self._read():
            now = self.now()
            for key in keys:
                session = self._session_row(key)
                if session is None:
                    continue
                entries.append(
                    _AuditEntry(
                        ts=now,
                        account=key.account,
                        host=host,
                        session=int(session["id"]),
                        harness=key.harness,
                        session_id=key.session_id,
                        what=what,
                    )
                )
            if in_writer and entries:
                self._insert_audit_entries(entries)
                return
        if entries:
            self._audit.enqueue(entries)

    # --- Search -----------------------------------------------------------

    def search_index(self) -> SearchIndex:
        """The search data (see the transcript search spec), opened on first
        use."""
        with self._search_lock:
            if self._search is None:
                self._search = SearchIndex(self.data_dir / SEARCH_FILE)
            return self._search

    def text_target(self, key: SessionKey, generation: str) -> tuple[int, int]:
        """The fork offset and the length of a generation of the session.
        Use it in an authorized read."""
        gen = self._gen_in_session(key, generation)
        return gen.fork_offset, gen.length

    def read_passages(
        self, key: SessionKey, generation: str, start: int, end: int | None, limit: int
    ) -> PassageRange:
        """The passages of bytes `[start, end)` of a generation, including the
        passages of the prefix that it inherits from its parents (see
        "Passage read" in the transcript search spec).

        Use it in `read_authorized`: authorization and generation lookup see
        one snapshot of the index, and generation ids are unique, so rows
        that a stopped purge left belong to no generation that the index has."""
        gen = self._gen_in_session(key, generation)
        if end is None or end > gen.length:
            end = gen.length
        if start > end:
            raise StoreError("bad_range", "invalid range")
        parts: list[TextPart] = []
        g = gen
        hi = end
        cap: int | None = None
        while True:
            lo = max(start, g.fork_offset)
            if lo < hi:
                parts.append(TextPart(g.id, lo, hi, cap))
            hi = min(hi, g.fork_offset)
            if g.parent is None or start >= hi:
                break
            # The record across the fork offset can be different in the
            # child, so a passage of a parent must end before it.
            cap = hi
            g = self._gen(g.parent)
        read = self.search_index().read_passages(parts, start, limit, MAX_BODY)
        return {
            "generation": gen.id,
            "length": gen.length,
            "fork_offset": gen.fork_offset,
            "start": read.start,
            "end": end,
            "covered": read.covered,
            "passages": read.passages,
        }

    def log_generations(self, key: SessionKey) -> dict[str, tuple[str, int, int]]:
        """The path of the log, the length and the fork offset of each
        generation of the logs of the session. Use it in an authorized
        read."""
        session = self._require_session(key)
        rows = self._db.execute(
            "SELECT g.id, f.path, g.length, g.fork_offset FROM generations g "
            "JOIN files f ON g.file = f.id WHERE f.session = ?",
            (session["id"],),
        ).fetchall()
        return {r["id"]: (r["path"], r["length"], r["fork_offset"]) for r in rows}

    @_reading
    def generation_owners(
        self, account: str, generations: Sequence[str]
    ) -> dict[str, tuple[str, str]]:
        """The session (harness, session id) of each generation of
        `generations` that exists in `account`."""
        rows = self._db.execute(
            "SELECT g.id, s.harness, s.session_id FROM generations g "
            "JOIN files f ON g.file = f.id JOIN sessions s ON f.session = s.id "
            "WHERE s.account = ? AND g.id IN (SELECT value FROM json_each(?))",
            (account, json.dumps(list(generations))),
        ).fetchall()
        return {r["id"]: (r["harness"], r["session_id"]) for r in rows}

    def sweep_search(self) -> int:
        """Delete the search data of generations that are not in the index:
        a stop between the commit of a purge and the deletion of its search
        data can leave them. Return the number of generations."""
        if self._search is None and not (self.data_dir / SEARCH_FILE).exists():
            return 0
        index = self.search_index()
        known = index.generations()
        with self._read():
            rows = self._db.execute(
                "SELECT id FROM generations WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(known)),),
            ).fetchall()
        gone = sorted(known - {r["id"] for r in rows})
        index.delete_generations(gone)
        return len(gone)

    def _delete_search(self, generations: list[str]) -> None:
        """Delete the search data of purged generations. The search results
        go through the index, so a failure here shows no purged text; the
        next `sweep_search` deletes it."""
        if not generations:
            return
        if self._search is None and not (self.data_dir / SEARCH_FILE).exists():
            return
        try:
            self.search_index().delete_generations(generations)
        except sqlite3.Error:
            log.exception("could not delete the search data of purged generations")

    # --- Purge (admin) -----------------------------------------------------

    def _descendants(self, generation: str) -> list[str]:
        """`generation` and every generation forked from it, children first."""
        order: list[str] = []
        stack = [generation]
        while stack:
            current = stack.pop()
            order.append(current)
            stack.extend(
                r["id"]
                for r in self._db.execute(
                    "SELECT id FROM generations WHERE parent = ?", (current,)
                ).fetchall()
            )
        order.reverse()
        return order

    def _drop_generations(self, ids: list[str]) -> int:
        """Delete index rows of generations, children first. Return the
        number of segments removed."""
        segments = 0
        for gid in ids:
            segments += self._db.execute(
                "DELETE FROM segments WHERE generation = ?", (gid,)
            ).rowcount
            self._db.execute(
                "DELETE FROM contained_tips WHERE generation = ? OR within = ?",
                (gid, gid),
            )
            self._db.execute("DELETE FROM generations WHERE id = ?", (gid,))
        return segments

    def _unreferenced(self, digests: set[str]) -> list[str]:
        return [
            d
            for d in digests
            if self._db.execute(
                "SELECT 1 FROM blob_versions WHERE sha256 = ? LIMIT 1", (d,)
            ).fetchone()
            is None
        ]

    def _record_purge(self, target: str, reason: str) -> None:
        self._db.execute(
            "INSERT INTO purges (ts, target, reason) VALUES (?, ?, ?)",
            (self.now(), target, reason),
        )

    def _remove_files(self, generations: list[str], digests: list[str]) -> None:
        # After the commit: the index no longer refers to these files, so a
        # reader that gets here finds no row first.
        for gid in generations:
            self._framelog(gid).path.unlink(missing_ok=True)
        self._delete_search(generations)
        # Another process can add a reference after the purge commits.
        # Recheck under a database writer lock, and keep it through unlink.
        with self._tx():
            for digest in self._unreferenced(set(digests)):
                self.objects.remove(digest)

    def purge_session(self, key: SessionKey, reason: str) -> dict[str, int]:
        """Remove a session and all its data. Its id is free again: a host
        that still has the session and syncs it starts a new copy."""
        with self._tx():
            session = self._require_session(key)
            sid = session["id"]
            for table in _COPY_MARKS:
                self._advance_copies(table)
            files = self._db.execute(
                "SELECT id FROM files WHERE session = ?", (sid,)
            ).fetchall()
            generations: list[str] = []
            for f in files:
                roots = [g.id for g in self._gens_of_file(f["id"]) if g.parent is None]
                for root in roots:
                    generations.extend(self._descendants(root))
            segments = self._drop_generations(generations)
            digests = {
                r["sha256"]
                for r in self._db.execute(
                    "SELECT v.sha256 FROM blob_versions v JOIN files f ON f.id = v.file "
                    "WHERE f.session = ?",
                    (sid,),
                ).fetchall()
            }
            versions = 0
            for f in files:
                versions += self._db.execute(
                    "DELETE FROM blob_versions WHERE file = ?", (f["id"],)
                ).rowcount
            for table in ("metadata_events", "placements", "teleports", "grants"):
                self._db.execute(f"DELETE FROM {table} WHERE session = ?", (sid,))
            status_events = self._db.execute(
                "DELETE FROM status_events WHERE session = ?", (sid,)
            ).rowcount
            liveness = self._db.execute(
                "DELETE FROM session_liveness WHERE session = ?", (sid,)
            ).rowcount
            self._db.execute("DELETE FROM wake_requests WHERE session = ?", (sid,))
            self._db.execute(
                "DELETE FROM project_events "
                "WHERE account = ? AND harness = ? AND session_id = ?",
                (key.account, key.harness, key.session_id),
            )
            # A delete of the root events would make an older root session
            # the root again. With no session in the latest root event,
            # there is no root session.
            self._db.execute(
                "UPDATE root_events SET session_id = NULL "
                "WHERE account = ? AND session_id = ?",
                (key.account, key.session_id),
            )
            self._db.execute("DELETE FROM files WHERE session = ?", (sid,))
            self._db.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            # `_advance_copies` ran at the start of this transaction, and a
            # delete makes no copy stale.
            for table in _COPY_MARKS:
                self._set_mark(table)
            orphans = self._unreferenced(digests)
            self._record_purge(
                f"session {key.account}/{key.harness}/{key.session_id}", reason
            )
        self._remove_files(generations, orphans)
        return {
            "generations": len(generations),
            "segments": segments,
            "blob_versions": versions,
            "objects": len(orphans),
            "status_events": status_events,
            "liveness": liveness,
        }

    def purge_generation(
        self, key: SessionKey, generation: str, reason: str
    ) -> dict[str, int]:
        """Remove a generation and every generation forked from it (they
        inherit its bytes)."""
        with self._tx():
            gen = self._gen_in_session(key, generation)
            generations = self._descendants(generation)
            segments = self._drop_generations(generations)
            left = self._db.execute(
                "SELECT COUNT(*) FROM generations WHERE file = ?", (gen.file,)
            ).fetchone()[0]
            if left == 0:
                versions = self._db.execute(
                    "SELECT COUNT(*) FROM blob_versions WHERE file = ?", (gen.file,)
                ).fetchone()[0]
                if versions:
                    self._db.execute(
                        "UPDATE files SET kind = 'blob' WHERE id = ?", (gen.file,)
                    )
                else:
                    self._db.execute("DELETE FROM files WHERE id = ?", (gen.file,))
            self._record_purge(
                f"generation {key.account}/{key.harness}/{key.session_id}/"
                f"{generation} (+{len(generations) - 1} forked)",
                reason,
            )
        self._remove_files(generations, [])
        return {"generations": len(generations), "segments": segments}

    def purge_blob_version(
        self, key: SessionKey, path: str, version: int, reason: str
    ) -> dict[str, int]:
        with self._tx():
            session = self._require_session(key)
            file = self._file_row(session["id"], path)
            if file is None:
                raise NotFound("file")
            row = self._db.execute(
                "SELECT sha256 FROM blob_versions WHERE file = ? AND version = ?",
                (file["id"], version),
            ).fetchone()
            if row is None:
                raise NotFound("version")
            self._db.execute(
                "DELETE FROM blob_versions WHERE file = ? AND version = ?",
                (file["id"], version),
            )
            left = self._db.execute(
                "SELECT COUNT(*) FROM blob_versions WHERE file = ?", (file["id"],)
            ).fetchone()[0]
            if left == 0 and file["kind"] == "blob":
                self._db.execute("DELETE FROM files WHERE id = ?", (file["id"],))
            orphans = self._unreferenced({row["sha256"]})
            self._record_purge(
                f"blob {key.account}/{key.harness}/{key.session_id}/{path}@{version}",
                reason,
            )
        self._remove_files([], orphans)
        return {"blob_versions": 1, "objects": len(orphans)}

    # --- Manifest and lists ---------------------------------------------

    @_reading
    def manifest(self, key: SessionKey) -> Manifest:
        session = self._require_session(key)
        files: list[LogManifest | BlobManifest] = []
        for f in self._db.execute(
            "SELECT * FROM files WHERE session = ? ORDER BY path", (session["id"],)
        ).fetchall():
            if f["kind"] == "log":
                gens = self._gens_of_file(f["id"])
                active, _, _ = self._file_branches(f["id"])
                if active is None:
                    continue
                files.append(
                    {
                        "path": f["path"],
                        "kind": "log",
                        "generations": [
                            {**self._gen_info(g), "last_host": self._last_writer(g)}
                            for g in gens
                        ],
                        "active": active.id,
                        "versions": [
                            self._blob_version(v)
                            for v in self._db.execute(
                                "SELECT * FROM blob_versions WHERE file = ? "
                                "ORDER BY version",
                                (f["id"],),
                            ).fetchall()
                        ],
                    }
                )
            else:
                versions = self._db.execute(
                    "SELECT * FROM blob_versions WHERE file = ? ORDER BY version",
                    (f["id"],),
                ).fetchall()
                files.append(
                    {
                        "path": f["path"],
                        "kind": "blob",
                        "versions": [self._blob_version(v) for v in versions],
                    }
                )
        teleports: list[TeleportEvent] = []
        for t in self._db.execute(
            "SELECT * FROM teleports WHERE session = ? ORDER BY created",
            (session["id"],),
        ).fetchall():
            event: TeleportEvent = {
                "id": t["id"],
                "target_host": t["target_host"],
                "target_workspace": t["target_workspace"],
                "steal": bool(t["steal"]),
                "created": t["created"],
            }
            if t["source"] is not None:
                event["source"] = json.loads(t["source"])
            teleports.append(event)
        manifest: Manifest = {
            "harness": key.harness,
            "session_id": key.session_id,
            "metadata": self._latest_metadata(session["id"]),
            "state": self._session_state(session["id"]),
            "placements": self._placements(session["id"]),
            "teleports": teleports,
            "files": files,
        }
        if session["forked_from_session"] is not None:
            manifest["forked_from"] = {
                "session_id": session["forked_from_session"],
                "source_generation": session["forked_from_generation"],
                "source_offset": session["forked_from_offset"],
                "created": session["created"],
            }
        # A heartbeat, a status write or a wake must not make a restore
        # stale. An append changes `last_append`, but the files show the
        # append too.
        state = {
            name: value
            for name, value in manifest["state"].items()
            if name
            not in ("status", "liveness", "last_append", "wake_request", "requests")
        }
        hashed = {**manifest, "state": state}
        manifest["revision"] = hashlib.sha256(
            json.dumps(hashed, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return manifest

    @_reading
    def list_sessions(
        self,
        account: str,
        host: str,
        scope: ReadScope,
        harness: str | None = None,
        on_host: str | None = None,
        workspace: str | None = None,
        since: str | None = None,
        title: str | None = None,
        statuses: set[str] | None = None,
        open_only: bool = False,
        lease_host: str | None = None,
        liveness: set[str] | None = None,
        limit: int = 200,
        before: ListPosition | None = None,
        top_level: bool = False,
        parent: str | None = None,
        origin: str | None = None,
        wake_pending: bool = False,
        project: str | None = None,
        projects: bool = False,
        text: str | None = None,
        sessions: Sequence[tuple[str, str]] | None = None,
    ) -> list[SessionSummary]:
        """List readable sessions, newest first. See `list_sessions_page`."""
        return self.list_sessions_page(
            account,
            host,
            scope,
            harness=harness,
            on_host=on_host,
            workspace=workspace,
            since=since,
            title=title,
            statuses=statuses,
            open_only=open_only,
            lease_host=lease_host,
            liveness=liveness,
            limit=limit,
            before=before,
            top_level=top_level,
            parent=parent,
            origin=origin,
            wake_pending=wake_pending,
            project=project,
            projects=projects,
            text=text,
            sessions=sessions,
        )[0]

    @_reading
    def list_sessions_page(
        self,
        account: str,
        host: str,
        scope: ReadScope,
        harness: str | None = None,
        on_host: str | None = None,
        workspace: str | None = None,
        since: str | None = None,
        title: str | None = None,
        statuses: set[str] | None = None,
        open_only: bool = False,
        lease_host: str | None = None,
        liveness: set[str] | None = None,
        limit: int = 200,
        before: ListPosition | None = None,
        top_level: bool = False,
        parent: str | None = None,
        origin: str | None = None,
        wake_pending: bool = False,
        project: str | None = None,
        projects: bool = False,
        text: str | None = None,
        sessions: Sequence[tuple[str, str]] | None = None,
    ) -> tuple[list[SessionSummary], ListPosition | None]:
        """List readable sessions, newest first, after the position `before`.

        Return the sessions and the position of the last one, or None for the
        position if the list has no more sessions. Without the `title` and
        `liveness` filters, the position is None exactly at the end of the
        list. With them, the next page can be empty.

        `statuses` and `liveness` can contain `none`, which matches a session
        with no status event or with no liveness. `open_only` keeps the
        sessions whose latest status is not `done`.

        `top_level` keeps the sessions with no parent and no `automation`
        metadata. `parent` keeps the children of the session with that id,
        and `origin` the sessions that it started.
        `wake_pending` keeps the sessions with a pending wake request.
        `project` keeps the sessions with that stored project (a session id
        or `root`), and `projects` adds the project fields to each state.
        `text` keeps the sessions whose title or status note has it, without
        regard to case. `sessions` keeps the sessions with these keys
        (harness, session id).

        SQL applies all filters except `title`, `text` and `liveness`, and
        sorts with the index `sessions_recent`. Without these filters, SQL also
        applies the limit. With them, the store reads the rows in batches
        until it has `limit` sessions. Only the sessions that the list
        returns get the queries for their state, metadata, and placement.
        """
        where = ["s.account = :account"]
        params: dict[str, Any] = {"account": account, "host": host}
        if before is not None:
            # The first term lets SQLite start the index scan at the position.
            where.append(
                f"{_SORT_KEY} <= :before_key AND ({_SORT_KEY}, s.harness, "
                "s.session_id) < (:before_key, :before_harness, :before_session)"
            )
            params["before_key"] = before.sort_key
            params["before_harness"] = before.harness
            params["before_session"] = before.session_id
        if harness is not None:
            where.append("s.harness = :harness")
            params["harness"] = harness
        if sessions is not None:
            where.append(
                "(s.harness, s.session_id) IN (SELECT json_extract(value, '$[0]'), "
                "json_extract(value, '$[1]') FROM json_each(:session_keys))"
            )
            params["session_keys"] = json.dumps([list(k) for k in sessions])
        if top_level:
            where.append("s.top_level = 1")
        if parent is not None:
            where.append("s.parent = :parent")
            params["parent"] = parent
        if origin is not None:
            where.append("s.origin = :origin")
            params["origin"] = origin
        graph = self._graph(account) if project is not None or projects else None
        if project is not None:
            assert graph is not None
            where.append("s.session_id IN (SELECT value FROM json_each(:project_ids))")
            params["project_ids"] = json.dumps(
                [sid for sid in graph.nodes if graph.stored(sid)[0] == project]
            )
        if since is not None:
            where.append(f"{_SORT_KEY} >= :since")
            params["since"] = since
        if lease_host is not None:
            where.append("s.lease_state = 'held' AND s.lease_host = :lease_host")
            params["lease_host"] = lease_host
        if on_host is not None:
            where.append(
                "EXISTS (SELECT 1 FROM placements p "
                "WHERE p.session = s.id AND p.host = :on_host)"
            )
            params["on_host"] = on_host
        if workspace is not None:
            where.append(
                "EXISTS (SELECT 1 FROM placements p "
                "WHERE p.session = s.id AND p.workspace = :workspace)"
            )
            params["workspace"] = workspace
        if statuses is not None:
            names = sorted(statuses - {"none"})
            matches = ["0"]
            for i, name in enumerate(names):
                params[f"status{i}"] = name
            if names:
                listed = ", ".join(f":status{i}" for i in range(len(names)))
                matches.append(f"s.status IN ({listed})")
            if "none" in statuses:
                matches.append("s.status IS NULL")
            where.append(f"({' OR '.join(matches)})")
        if open_only:
            where.append("(s.status IS NULL OR s.status != 'done')")
        if wake_pending:
            where.append(
                "EXISTS (SELECT 1 FROM wake_requests w "
                f"WHERE w.session = s.id AND {_WAKE_PENDING})"
            )
        if scope != "all":
            # Last, so that the simple filters skip its subqueries.
            where.append(_READABLE)
            params["granted"] = int(scope == "granted")
        sql = (
            f"SELECT s.*, {_SORT_KEY} AS sort_key FROM sessions s "
            f"WHERE {' AND '.join(where)} ORDER BY {_RECENT}"
        )
        in_python = title is not None or liveness is not None or text is not None
        needle = text.lower() if text is not None else None
        if not in_python:
            # One more row than the limit tells if the list has more rows.
            sql += " LIMIT :limit + 1"
            params["limit"] = limit
        cursor = self._db.execute(sql, params)

        def candidates() -> Iterator[sqlite3.Row]:
            while rows := cursor.fetchmany(max(limit, 50)):
                yield from rows

        out: list[SessionSummary] = []
        last: sqlite3.Row | None = None
        refs: dict[str, ProjectRef | None] = {}
        try:
            rows = candidates()
            for row in rows:
                if len(out) >= limit:
                    break
                metadata = self._clean_metadata(row["metadata"])
                if title is not None and (
                    title.lower() not in (metadata.get("title") or "").lower()
                ):
                    continue
                state, excerpt = self._session_state_and_excerpt(row)
                if needle is not None and not _has_text(metadata, state, needle):
                    continue
                live = state.get("liveness")
                live_name = live["state"] if live is not None else "none"
                if liveness is not None and live_name not in liveness:
                    continue
                out.append(
                    self._summary(
                        row, metadata, state, excerpt, graph, host, scope, refs
                    )
                )
                last = row
            else:
                # The rows ended before the list was full.
                last = None
        finally:
            cursor.close()
        if last is None:
            return out, None
        return out, ListPosition(last["sort_key"], last["harness"], last["session_id"])

    def _summary(
        self,
        row: sqlite3.Row,
        metadata: SessionMetadata,
        state: SessionStateBody,
        excerpt: str | None,
        graph: Graph | None,
        host: str,
        scope: ReadScope,
        refs: dict[str, ProjectRef | None],
    ) -> SessionSummary:
        """The list entry of the session `row`. With `graph`, the state has
        the project fields."""
        if graph is not None:
            state.update(  # type: ignore[typeddict-item]
                self._project_fields(row, graph, host, scope, refs)
            )
        summary: SessionSummary = {
            "harness": row["harness"],
            "session_id": row["session_id"],
            "metadata": metadata,
            "state": state,
        }
        placement = self._last_placement(row["id"])
        if placement is not None:
            summary["last_placement"] = placement
        if excerpt is not None:
            summary["excerpt"] = excerpt
        return summary

    @_reading
    def root_summary(
        self, account: str, host: str, scope: ReadScope
    ) -> SessionSummary | None:
        """The list entry of the root session, with the project fields. None
        if there is no root session or `host` cannot read it."""
        graph = self._graph(account)
        if graph.root is None:
            return None
        row = self._session_by_id(account, graph.root)
        if row is None or not self._can_read_row(row, host, scope):
            return None
        state, excerpt = self._session_state_and_excerpt(row)
        metadata = self._clean_metadata(row["metadata"])
        return self._summary(row, metadata, state, excerpt, graph, host, scope, {})

    @_reading
    def list_workspaces(
        self, account: str, host: str, scope: ReadScope
    ) -> list[dict[str, str | int]]:
        """Workspaces of the sessions that `host` can read, latest first.

        `sessions` is the number of sessions with a placement in the
        workspace. A session that came back to a workspace counts once.
        """
        readable = "" if scope == "all" else f"AND {_READABLE}"
        rows = self._db.execute(
            f"""
            SELECT p.host AS host, p.workspace AS workspace,
                   MAX(p.last_seen) AS last_seen,
                   COUNT(DISTINCT p.session) AS sessions
            FROM sessions s JOIN placements p ON p.session = s.id
            WHERE s.account = :account {readable}
            GROUP BY p.host, p.workspace
            ORDER BY last_seen DESC, p.host, p.workspace
            """,
            {"account": account, "host": host, "granted": int(scope == "granted")},
        ).fetchall()
        return [
            {
                "host": r["host"],
                "workspace": r["workspace"],
                "last_seen": r["last_seen"],
                "sessions": r["sessions"],
            }
            for r in rows
        ]

    @staticmethod
    def _gen_info(gen: _Gen) -> GenerationInfo:
        info: GenerationInfo = {
            "id": gen.id,
            "cause": gen.cause,  # type: ignore[typeddict-item]
            "length": gen.length,
            "activity": gen.activity,
            "host": gen.host,
            "created": gen.created,
            "last_append": gen.last_append,
        }
        if gen.parent is not None:
            info["parent"] = gen.parent
            info["fork_offset"] = gen.fork_offset
        return info


class _Transaction:
    """`with store._tx():` runs the body in one write transaction on the
    writer connection, under the store lock."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._depth_owner = False
        self._outer: sqlite3.Connection | None = None
        self._begun = 0.0

    def __enter__(self) -> None:
        store = self._store
        writer = store._writer
        self._outer = getattr(store._local, "db", None)
        if self._outer is not None and self._outer is not writer:
            # The write would not be in the snapshot of the read. A read path
            # that writes must use a write transaction from its start.
            raise RuntimeError("a write transaction inside a read transaction")
        start = time.monotonic()
        store._lock.acquire()
        try:
            if not writer.in_transaction:
                writer.execute("BEGIN IMMEDIATE")
                self._depth_owner = True
                self._begun = time.monotonic()
        except BaseException:
            store._lock.release()
            raise
        finally:
            _add_wait(True, time.monotonic() - start)
        store._local.db = writer

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        store = self._store
        try:
            if self._depth_owner:
                if exc_type is None:
                    store._writer.execute("COMMIT")
                else:
                    store._writer.execute("ROLLBACK")
        finally:
            store._local.db = self._outer
            store._lock.release()
            if self._depth_owner and store._on_writer_hold is not None:
                store._on_writer_hold(time.monotonic() - self._begun)
