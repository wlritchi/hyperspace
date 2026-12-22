"""The sync engine: upload the local files of a session.

See "Append protocol" in the spec. For a log, the client keeps a cursor: the
generation that it appends to, the length that it uploaded, the file's
device and inode, and the segments that it uploaded. Before an append it
checks that the local file still starts with those segments. If it does not
(the harness shortened or rewrote the file), it forks a `rewrite` generation
at the end of the last segment that still matches.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, cast

from hyperspace_client import projects, status
from hyperspace_client.api import Api, ApiError, AppendConflict
from hyperspace_client.harness_api import Adapter, LocalFile, LocalSession
from hyperspace_client.reach import Way
from hyperspace_client.state import (
    LEASE_FIELDS,
    Cursor,
    Segment,
    SessionRecord,
    State,
)
from hyperspace_protocol import MAX_BODY, SessionMetadata, SessionStateBody

log = logging.getLogger("hyperspace")

# Upload at most this much in one append. A smaller size than the server
# limit leaves room for headers and keeps each request short.
CHUNK = MAX_BODY // 2
# A record that is larger than CHUNK goes up in one append if it is at most
# this size. The margin keeps the compressed body below the server limit,
# also for data that does not compress.
RECORD_MAX = MAX_BODY - MAX_BODY // 128
# A rewritten file with no new complete record gets its fork only after it
# has not changed for this many seconds (see `Syncer.sync_log`).
REWRITE_SETTLE = 60.0


@dataclass
class Context:
    api: Api
    state: State
    adapter: Adapter
    host: str


@dataclass
class SyncResult:
    uploaded: int = 0
    files: int = 0
    session: SessionStateBody | None = None
    diverged: bool = False
    errors: list[str] = field(default_factory=list[str])


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Source:
    """The bytes of a session file: the file on disk, or the bytes that
    `Adapter.read` gives for it, for example from a compressed file. The
    source asks the adapter once, at the first read."""

    def __init__(
        self, path: Path, read: Callable[[], bytes | None] = lambda: None
    ) -> None:
        self.path = path
        self._read = read
        self._data: bytes | None = None
        self._asked = False

    @classmethod
    def of(cls, adapter: Adapter, file: LocalFile) -> Source:
        return cls(file.path, lambda: adapter.read(file))

    def _whole(self) -> bytes | None:
        if not self._asked:
            self._data = self._read()
            self._asked = True
        return self._data

    def size(self, st: os.stat_result) -> int:
        """The number of bytes, for a file on disk whose stat is `st`."""
        data = self._whole()
        return st.st_size if data is None else len(data)

    def open(self) -> BinaryIO:
        data = self._whole()
        return open(self.path, "rb") if data is None else io.BytesIO(data)

    def read(self, start: int, end: int | None = None) -> bytes:
        with self.open() as f:
            f.seek(start)
            return f.read() if end is None else f.read(end - start)


def _chunk_size(data: bytes, size: int, limit: int) -> int:
    """The length of the next piece of `data` to upload. The piece ends at
    the last newline in the first `size` bytes. If there is no such newline,
    the piece is the first record, when that record is at most `limit`
    bytes. Otherwise the piece is `size` bytes of a record that is too large
    for one request."""
    if len(data) <= size:
        return len(data)
    cut = data.rfind(b"\n", 0, size)
    if cut >= 0:
        return cut + 1
    cut = data.find(b"\n", size, limit)
    return cut + 1 if cut >= 0 else size


def _record_start(src: Source, offset: int) -> int:
    """The offset where the record that holds byte `offset` starts: just
    after the last newline before `offset`, or 0."""
    pos = offset
    with src.open() as f:
        while pos > 0:
            start = max(0, pos - CHUNK)
            f.seek(start)
            cut = f.read(pos - start).rfind(b"\n")
            if cut >= 0:
                return start + cut + 1
            pos = start
    return 0


def _records_ending(
    src: Source, record: int, offset: int, piece: bytes
) -> tuple[bytes, int]:
    """The complete records that end in `piece`, which is at `offset` in
    `src`, and the start of the record after them. `record` is
    the start of the record that holds `offset`. It can be before `offset`,
    when an earlier piece holds the start of that record."""
    cut = piece.rfind(b"\n")
    if cut < 0:
        return b"", record
    stop = offset + cut + 1
    if record == offset:
        return piece[: cut + 1], stop
    return src.read(record, stop), stop


def _matching_prefix(src: Source, segments: list[Segment]) -> tuple[int, list[Segment]]:
    """The end of the longest run of uploaded segments, from offset 0, that
    the local file still holds. Return (end, the matching segments)."""
    kept: list[Segment] = []
    end = 0
    with src.open() as f:
        for seg in segments:
            if seg.offset != end:
                break
            f.seek(seg.offset)
            if _sha(f.read(seg.length)) != seg.sha256:
                break
            kept.append(seg)
            end = seg.offset + seg.length
    return end, kept


def _unchanged(cursor: Cursor, st: os.stat_result) -> bool:
    return (cursor.dev, cursor.ino, cursor.size, cursor.mtime_ns) == (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
    )


def _mark_read(cursor: Cursor, st: os.stat_result) -> None:
    """Record the stat from before the read, so that a change during the
    read shows as a difference at the next sync."""
    cursor.size, cursor.mtime_ns = st.st_size, st.st_mtime_ns


def _last_segment_ok(src: Source, cursor: Cursor) -> bool:
    if not cursor.segments:
        return True
    seg = cursor.segments[-1]
    return _sha(src.read(seg.offset, seg.offset + seg.length)) == seg.sha256


class Syncer:
    def __init__(
        self,
        ctx: Context,
        session: LocalSession,
        workspace: str,
        empty_rewrites: bool = False,
    ) -> None:
        """`empty_rewrites`: fork a `rewrite` generation at once also when
        the rewritten file has no new complete record. Without it, the fork
        waits for such a record or for the file to settle (see
        `sync_log`)."""
        self.ctx = ctx
        self.session = session
        self.workspace = workspace
        self.empty_rewrites = empty_rewrites
        self.result = SyncResult()
        # The source of each log in this sync (see `sync_log`).
        self._sources: dict[Path, Source] = {}

    def _src(self, f: LocalFile) -> Source:
        src = self._sources.get(f.path)
        if src is None:
            src = self._sources[f.path] = Source.of(self.ctx.adapter, f)
        return src

    @property
    def _h(self) -> str:
        return self.session.harness

    @property
    def _sid(self) -> str:
        return self.session.session_id

    # --- Logs ------------------------------------------------------------------

    def _new_cursor(self, f: LocalFile, generation: str, st: os.stat_result) -> Cursor:
        return Cursor(
            local_path=str(f.path),
            server=self.ctx.api.cache_identity,
            harness=self._h,
            session_id=self._sid,
            rel_path=f.rel_path,
            generation=generation,
            length=0,
            dev=st.st_dev,
            ino=st.st_ino,
        )

    def _active_log(self, rel_path: str) -> tuple[str, int] | None:
        """The leaf and the length of the server's active branch of a log,
        or None if the server has no such log."""
        manifest = self.ctx.api.manifest(self._h, self._sid)
        entry = next(
            (
                e
                for e in manifest["files"]
                if e["path"] == rel_path and e["kind"] == "log"
            ),
            None,
        )
        if entry is None or entry["kind"] != "log":
            return None
        active = entry["active"]
        return active, next(
            g["length"] for g in entry["generations"] if g["id"] == active
        )

    def _common_end(self, f: LocalFile, generation: str, start: int, limit: int) -> int:
        """The end of the bytes from `start` to `limit` that the local file
        and the server's `generation` share."""
        common = start
        while common < limit:
            end = min(common + CHUNK, limit)
            remote = self.ctx.api.read_log(self._h, self._sid, generation, common, end)
            local = self._src(f).read(common, end)
            if remote == local:
                common = end
                continue
            for i, (a, b) in enumerate(zip(remote, local, strict=False)):
                if a != b:
                    common += i
                    break
            else:
                common += min(len(remote), len(local))
            break
        return common

    def _adopt_remote(
        self, f: LocalFile, st: os.stat_result, local_size: int
    ) -> Cursor:
        """The server already has this file, but the client has no cursor
        (for example, its state was lost, or a different host made the
        file first). Find how much of the server's active branch the local
        file holds, and continue from there. A local file that is a prefix
        of the branch continues the branch: it is behind the server."""
        found = self._active_log(f.rel_path)
        if found is None:
            raise ApiError(
                409, "exists", "the server has the file but no active branch"
            )
        active, length = found
        common = self._common_end(f, active, 0, min(length, local_size))
        cursor = self._new_cursor(f, active, st)
        if common in (length, local_size):
            cursor.length = common
        else:
            gen = self.ctx.api.create_generation(
                self._h,
                self._sid,
                self.workspace,
                f.rel_path,
                "diverge",
                active,
                common,
            )
            cursor.generation = gen["id"]
            cursor.length = common
            self.result.diverged = True
        if cursor.length:
            cursor.segments = [
                Segment(0, cursor.length, _sha(self._src(f).read(0, cursor.length)))
            ]
        return cursor

    def _prepare_cursor(
        self, f: LocalFile, st: os.stat_result
    ) -> tuple[Cursor | None, bool]:
        """The cursor of `f`, and True if the file was rewritten. For a
        rewrite, the cursor moves back to the end of the segments that still
        match, and its generation is the one to fork from. It is not saved:
        `_fork_rewrite` saves it."""
        state = self.ctx.state
        server = self.ctx.api.cache_identity
        # A harness can move a log to a different directory, for example at a
        # `/cd`. A cursor at a path with no file is then stale. If the file
        # comes back to that path later, a sync from that cursor would fork a
        # false `rewrite` from an old generation.
        for other in state.cursor_paths(server, self._h, self._sid, f.rel_path):
            if other != f.path and not other.exists():
                state.forget_cursor(other)
        cursor = state.cursor(f.path, server)
        if cursor is None or (cursor.harness, cursor.session_id, cursor.rel_path) != (
            self._h,
            self._sid,
            f.rel_path,
        ):
            return None, False
        if _unchanged(cursor, st):
            return cursor, False
        rewritten = (
            (st.st_dev, st.st_ino) != (cursor.dev, cursor.ino)
            or self._src(f).size(st) < cursor.length
            or not _last_segment_ok(self._src(f), cursor)
        )
        if not rewritten:
            return cursor, False
        end, kept = _matching_prefix(self._src(f), cursor.segments)
        continued = self._continue_active(f, st, cursor, end == cursor.length)
        if continued is not None:
            return continued, False
        cursor.length = end
        cursor.segments = kept
        cursor.dev, cursor.ino = st.st_dev, st.st_ino
        return cursor, True

    def _continue_active(
        self, f: LocalFile, st: os.stat_result, cursor: Cursor, intact: bool
    ) -> Cursor | None:
        """If the changed local file starts with all bytes of the server's
        active branch, return a new cursor at the end of that branch.

        The cursor can be older than the file: for example, the file moved
        to a different path and back. A `rewrite` from such a cursor would
        make a false branch. `intact` is True if the file still holds all
        segments of `cursor`. If the cursor is on the active generation,
        these segments are a part of the branch, and only the rest needs a
        read from the server.
        """
        found = self._active_log(f.rel_path)
        if found is None:
            return None
        active, length = found
        start = 0
        if cursor.generation == active:
            if not intact:
                return None
            start = cursor.length
        size = self._src(f).size(st)
        if length > size or self._common_end(f, active, start, length) != length:
            return None
        log.info("%s changed on disk, but continues the active branch", f.path)
        new = self._new_cursor(f, active, st)
        new.length = length
        new.segments = list(cursor.segments) if start else []
        if length > start:
            new.segments.append(
                Segment(start, length - start, _sha(self._src(f).read(start, length)))
            )
        return new

    def _fork_rewrite(self, f: LocalFile, cursor: Cursor) -> None:
        log.info("%s changed on disk; fork at %d", f.path, cursor.length)
        gen = self.ctx.api.create_generation(
            self._h,
            self._sid,
            self.workspace,
            f.rel_path,
            "rewrite",
            cursor.generation,
            cursor.length,
        )
        cursor.generation = gen["id"]
        self.ctx.state.save_cursor(cursor)

    def sync_log(self, f: LocalFile, metadata: dict[str, Any]) -> dict[str, Any]:
        try:
            st = f.path.stat()
        except FileNotFoundError:
            return metadata
        src = self._sources[f.path] = Source.of(self.ctx.adapter, f)
        cursor, rewritten = self._prepare_cursor(f, st)
        if cursor is not None and not rewritten and _unchanged(cursor, st):
            return metadata
        start = cursor.length if cursor is not None else 0
        pending = src.read(start)
        end = start + self.ctx.adapter.commit_boundary(f.rel_path, pending)
        if end <= start:
            if (
                rewritten
                and not self.empty_rewrites
                and 0 <= time.time() - st.st_mtime < REWRITE_SETTLE
            ):
                # A file that the harness is writing again (for example, set
                # aside and started again) can be empty or shorter for a
                # moment. Its fork would become the active branch, which a
                # restore then gives. The saved cursor does not change, so
                # the next sync finds the rewrite again. A file with an mtime
                # in the future did not come from such a write, and does not
                # wait.
                return metadata
            if cursor is not None:
                if rewritten:
                    self._fork_rewrite(f, cursor)
                _mark_read(cursor, st)
                self.ctx.state.save_cursor(cursor)
            return metadata
        if cursor is not None and rewritten:
            self._fork_rewrite(f, cursor)
        if cursor is None:
            try:
                gen = self.ctx.api.create_generation(
                    self._h, self._sid, self.workspace, f.rel_path, "root"
                )
                cursor = self._new_cursor(f, gen["id"], st)
            except ApiError as exc:
                if exc.code != "exists":
                    raise
                cursor = self._adopt_remote(f, st, end)
            self.ctx.state.save_cursor(cursor)
            if cursor.length:
                # Bytes that the server had before: they count for metadata.
                metadata = self.ctx.adapter.update_metadata(
                    metadata, f.rel_path, src.read(0, cursor.length)
                )
        # Each record goes with the append that holds its end. That append
        # carries the activity of the record, and the metadata includes the
        # record after that append. A record that is too large for one
        # request goes up in pieces, and two hosts can fork between two
        # pieces of a record. The last piece is after such a fork, so each
        # branch keeps the activity of the record that it does not share.
        record = _record_start(src, cursor.length)
        while cursor.length < end:
            before = cursor.length
            data = src.read(before, min(end, before + RECORD_MAX))
            piece = data[: _chunk_size(data, CHUNK, RECORD_MAX)]
            records, _ = _records_ending(src, record, before, piece)
            self._append(
                f, cursor, piece, self.ctx.adapter.activity(f.rel_path, records)
            )
            if cursor.length > before:
                if cursor.length != before + len(piece):
                    piece = src.read(before, cursor.length)
                records, record = _records_ending(src, record, before, piece)
                metadata = self.ctx.adapter.update_metadata(
                    metadata, f.rel_path, records
                )
        _mark_read(cursor, st)
        self.ctx.state.save_cursor(cursor)
        self.result.files += 1
        return metadata

    def _append(
        self, f: LocalFile, cursor: Cursor, chunk: bytes, activity: int
    ) -> None:
        """Append `chunk`, with `activity` activity records, at the cursor,
        or move the cursor past bytes that the server already has. On a
        conflict with other bytes, fork a `diverge` generation and append
        there."""
        api = self.ctx.api
        try:
            response = api.append(
                self._h,
                self._sid,
                self.workspace,
                cursor.generation,
                cursor.length,
                chunk,
                activity,
            )
        except AppendConflict as conflict:
            if conflict.session is not None:
                self.result.session = conflict.session
            if self._adopt_conflict(f, cursor, conflict.length, chunk):
                return
            gen = api.create_generation(
                self._h,
                self._sid,
                self.workspace,
                f.rel_path,
                "diverge",
                cursor.generation,
                cursor.length,
            )
            log.warning(
                "%s: another host appended to %s; new branch %s",
                self._sid,
                cursor.generation,
                gen["id"],
            )
            cursor.generation = gen["id"]
            self.ctx.state.save_cursor(cursor)
            self.result.diverged = True
            return
        # For a retry, the response holds the current generation length,
        # which can be larger than the end of `chunk`. The server checked
        # only the bytes of `chunk`, so the cursor moves past only those.
        # The next append finds any other bytes as a conflict.
        cursor.segments.append(Segment(cursor.length, len(chunk), _sha(chunk)))
        cursor.length += len(chunk)
        self.ctx.state.save_cursor(cursor)
        self.result.uploaded += len(chunk)
        self.result.session = response["session"]

    def _adopt_conflict(
        self, f: LocalFile, cursor: Cursor, length: int, chunk: bytes
    ) -> bool:
        """After a 409 for the append of `chunk`: if the server already has
        the local bytes after the cursor, move the cursor past them and
        return True. Examples: an earlier append committed, but the cursor
        did not save; or a different host appended the same bytes first.
        `length` is the server's generation length. If the local file is
        shorter, it is behind the server: the cursor moves only past
        `chunk`, and the next append compares again."""
        if length <= cursor.length:
            return False
        src = self._src(f)
        try:
            local_size = src.size(f.path.stat())
        except FileNotFoundError:
            return False
        stop = length if length <= local_size else cursor.length + len(chunk)
        offset = cursor.length
        digest = hashlib.sha256()
        while offset < stop:
            end = min(offset + CHUNK, stop)
            remote = self.ctx.api.read_log(
                self._h, self._sid, cursor.generation, offset, end
            )
            local = src.read(offset, end)
            if remote != local:
                return False
            digest.update(local)
            offset = end
        cursor.segments.append(
            Segment(cursor.length, stop - cursor.length, digest.hexdigest())
        )
        cursor.length = stop
        self.ctx.state.save_cursor(cursor)
        return True

    # --- Blobs ---------------------------------------------------------------------

    def _as_log(self, f: LocalFile) -> bool:
        """A file of the blob kind that is too large for one request goes
        up as a log, in chunks. The server then keeps the path as a log, so
        a file with a log cursor stays a log."""
        if self.ctx.state.cursor(f.path, self.ctx.api.cache_identity) is not None:
            return True
        try:
            return f.path.stat().st_size > MAX_BODY
        except FileNotFoundError:
            return False

    def sync_blob(self, f: LocalFile) -> bool:
        """Upload a changed blob. Return False if the server keeps the path
        as a log, for example after a lost log cursor."""
        try:
            st = f.path.stat()
        except FileNotFoundError:
            return True
        known = self.ctx.state.blob(
            f.path, self.ctx.api.cache_identity, self._h, self._sid, f.rel_path
        )
        if known is not None and known[:2] == (st.st_size, st.st_mtime_ns):
            return True
        if st.st_size > MAX_BODY:
            self.result.errors.append(f"{f.rel_path}: larger than {MAX_BODY} bytes")
            return True
        data = f.path.read_bytes()
        digest = _sha(data)
        if known is None or known[2] != digest:
            try:
                self.ctx.api.put_blob(
                    self._h, self._sid, self.workspace, f.rel_path, data
                )
            except ApiError as exc:
                if exc.code != "wrong_kind":
                    raise
                return False
            self.result.uploaded += len(data)
            self.result.files += 1
        self.ctx.state.save_blob(
            f.path,
            st.st_size,
            st.st_mtime_ns,
            digest,
            self.ctx.api.cache_identity,
            self._h,
            self._sid,
            f.rel_path,
        )
        return True

    # --- Session -------------------------------------------------------------------

    def run(self) -> SyncResult:
        state = self.ctx.state
        if state.get(f"restore_pending:{self._h}:{self._sid}"):
            raise ApiError(
                409, "restore_pending", "retry restore before syncing this session"
            )
        record = state.session(self._h, self._sid)
        record.workspace = self.workspace
        record.transcript = str(self.session.transcript)
        metadata = dict(record.metadata)
        files = self.ctx.adapter.files(self.session, metadata)
        # The transcript first: its records give the plan slug, and the
        # server creates the session and its lease from the first append.
        for f in files:
            if f.kind == "log":
                metadata = self.sync_log(f, metadata)
        for f in self.ctx.adapter.files(self.session, metadata):
            if f.kind != "blob":
                continue
            if self._as_log(f) or not self.sync_blob(f):
                metadata = self.sync_log(LocalFile(f.rel_path, "log", f.path), metadata)
        metadata = with_session_metadata(self.ctx.adapter, self.session, metadata)
        saved_links = state.get(f"launch_links:{self._h}:{self._sid}")
        if saved_links:
            metadata["links"] = {**metadata.get("links", {}), **json.loads(saved_links)}
        lid = metadata.get("links", {}).get("launch")
        linked_key = f"launch_linked:{self._h}:{self._sid}:{lid}"
        if lid and not state.get(linked_key):
            try:
                self.ctx.api.link_launch(self._h, lid, self._sid)
            except ApiError as exc:
                if not 400 <= exc.status < 500:
                    raise
                log.error("launch %s: session link rejected: %s", lid, exc)
                if exc.status == 409:
                    state.delete(f"launch_links:{self._h}:{self._sid}")
                    metadata.get("links", {}).pop("launch", None)
                    metadata.get("links", {}).pop("parent", None)
                    metadata.get("links", {}).pop("origin", None)
            state.put(linked_key, "1")
        server_meta = server_metadata(self.workspace, metadata)
        if server_meta != record.sent_metadata and self.result.files:
            self.ctx.api.add_metadata(
                self._h, self._sid, self.workspace, cast(SessionMetadata, server_meta)
            )
            record.sent_metadata = server_meta
        record.metadata = metadata
        fields = ("workspace", "transcript", "metadata", "sent_metadata")
        if self.result.session is not None:
            _note_session_state(record, self.result.session, self.ctx.host)
            status.observe(
                state, record, self.result.session.get("status"), self.ctx.host
            )
            fields += (*LEASE_FIELDS, "held_lease")
        # Only the columns that this sync sets: a hook that does not hold the
        # lock can save a newer lease state during the sync.
        state.save_session(record, fields)
        status.send_wanted(self.ctx, self.session)
        if self.result.files:
            projects.send_project(self.ctx.api, state, self._h, self._sid)
        return self.result


def with_session_metadata(
    adapter: Adapter, session: LocalSession, metadata: dict[str, Any]
) -> dict[str, Any]:
    """`metadata` with the metadata from the files that are not logs
    (`Adapter.session_metadata`). Its links go into the links of
    `metadata`."""
    extra = adapter.session_metadata(session)
    links = extra.pop("links", None)
    out = {**metadata, **extra}
    if links:
        out["links"] = {**metadata.get("links", {}), **links}
    return out


def server_metadata(workspace: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """The metadata of a session for the server: the keys that do not start
    with `_`, and the workspace."""
    return {
        "workspace": workspace,
        **{k: v for k, v in metadata.items() if not k.startswith("_")},
    }


def _note_session_state(
    record: SessionRecord, body: SessionStateBody, host: str
) -> None:
    lease = body["lease"]
    record.lease_state = lease["state"]
    record.lease_host = lease.get("host")
    if record.lease_state == "held" and record.lease_host == host:
        record.held_lease = True
    record.state = body["state"]
    record.state_updated = time.time()


def register_host(
    ctx: Context,
    force: bool = False,
    *,
    client: str | None = None,
    reach: Sequence[Way] | None = None,
    harnesses: Sequence[str] | None = None,
) -> None:
    """Register this host with the server, at most once a day, and again when
    a value changes. `client` and `reach` are the advertisement for remote
    attach (`reach.advertised`), and `harnesses` the harnesses that
    `attach --new` can start here."""
    info: dict[str, Any] = {
        "home": str(Path.home()),
        "os": os.uname().sysname.lower(),
        "config_dirs": [str(getattr(ctx.adapter, "config_dir", ""))],
    }
    if client is not None:
        info["client"] = client
    if reach is not None:
        info["reach"] = [w.entry() for w in reach]
    if harnesses is not None:
        info["harnesses"] = list(harnesses)
    stamp = json.dumps(info, sort_keys=True)
    last = ctx.state.get("host_registered")
    if not force and last is not None:
        when, _, previous = last.partition(" ")
        if previous == stamp and time.time() - float(when) < 86_400:
            return
    ctx.api.register_host(info)  # type: ignore[arg-type]
    ctx.state.put("host_registered", f"{time.time()} {stamp}")
