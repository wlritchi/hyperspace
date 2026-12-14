"""The row log of an agy conversation database.

See "The row log" in the agy restore spec. agy changes its database in place
(R-4), so the adapter backs up its rows instead of its file: a JSONL log of
`schema`, `put` and `del` records that only grows, except for a compaction.
A replay of the log gives a database that agy resumes (R-5).

This module knows SQLite, not the meaning of agy's tables, except in
`set_workspace`, which edits one protobuf of agy (R-7), and in the functions
of forks (R-13).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# A compaction writes a snapshot when the log is larger than this and larger
# than `COMPACT_RATIO` times a snapshot.
COMPACT_MIN = 1 << 20
COMPACT_RATIO = 4
_TIMEOUT = 5.0

Key = tuple[str, str]
Value = int | float | str | bytes | None


def _encode(value: Value) -> Any:
    if isinstance(value, bytes):
        return {"b64": base64.b64encode(value).decode()}
    return value


def _decode(value: Any) -> Value:
    if isinstance(value, dict):
        b64 = value.get("b64")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(b64, str):
            raise ValueError("bad value in the row log")  # noqa: TRY004
        return base64.b64decode(b64, validate=True)
    if value is None or isinstance(value, (int, float, str)):
        return value
    raise ValueError("bad value in the row log")


def _key(table: str, key: Any) -> Key:
    return (table, json.dumps(key, sort_keys=True))


@dataclass
class Snapshot:
    """The schema and the rows of a database. Each row maps column names to
    values; each key is (table, JSON of the primary key value)."""

    schema: dict[str, Any] = field(default_factory=dict[str, Any])
    rows: dict[Key, dict[str, Value]] = field(
        default_factory=dict[Key, dict[str, Value]]
    )

    def records(self) -> Iterator[dict[str, Any]]:
        """The records of a log whose replay gives this snapshot."""
        yield {"op": "schema", **self.schema}
        for (table, key), row in sorted(self.rows.items()):
            yield _put(table, json.loads(key), row)


def _put(table: str, key: Any, row: dict[str, Value]) -> dict[str, Any]:
    return {
        "op": "put",
        "table": table,
        "key": key,
        "row": {c: _encode(v) for c, v in row.items()},
    }


def _line(record: dict[str, Any]) -> bytes:
    return json.dumps(record, separators=(",", ":"), sort_keys=True).encode() + b"\n"


def dump(snap: Snapshot) -> bytes:
    """A row log whose replay gives `snap`: a compacted log."""
    return b"".join(_line(r) for r in snap.records())


def _hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(_line(record)).hexdigest()


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _primary_key(db: sqlite3.Connection, table: str) -> str | None:
    """The column of a primary key of one column, else None (use rowid)."""
    cols = [r for r in db.execute(f"PRAGMA table_info({_quote(table)})") if r[5]]
    return cols[0][1] if len(cols) == 1 else None


def read(path: Path) -> Snapshot:
    """Read a database in one read transaction, without a change to it. A
    reader sees the WAL of a writer (R-10)."""
    db = sqlite3.connect(
        f"file:{path}?mode=ro", uri=True, timeout=_TIMEOUT, isolation_level=None
    )
    try:
        db.execute("BEGIN")
        snap = Snapshot()
        snap.schema = {
            "user_version": db.execute("PRAGMA user_version").fetchone()[0],
            "page_size": db.execute("PRAGMA page_size").fetchone()[0],
            "auto_vacuum": db.execute("PRAGMA auto_vacuum").fetchone()[0],
            "sql": [
                sql
                for (sql,) in db.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
                    " AND name NOT LIKE 'sqlite_%' ORDER BY type = 'index', rowid"
                )
            ],
        }
        tables = [
            name
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
            )
        ]
        for table in tables:
            pk = _primary_key(db, table)
            select = "rowid, *" if pk is None else "*"
            cur = db.execute(f"SELECT {select} FROM {_quote(table)}")
            names = [d[0] for d in cur.description]
            for values in cur:
                row = dict(zip(names, values, strict=True))
                key = row.pop("rowid") if pk is None else row[pk]
                snap.rows[_key(table, key)] = row
        db.execute("COMMIT")
        return snap
    finally:
        db.close()


def replay(data: bytes) -> Snapshot:
    """The snapshot that a log gives. An incomplete last line is skipped."""
    snap = Snapshot()
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        op = record.get("op")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if op == "schema":
            snap.schema = {k: v for k, v in record.items() if k != "op"}  # pyright: ignore[reportUnknownVariableType]
        elif op in ("put", "del"):
            key = _key(str(record["table"]), record["key"])  # pyright: ignore[reportUnknownArgumentType]
            if op == "put":
                row: dict[str, Any] = record["row"]  # pyright: ignore[reportUnknownVariableType]
                snap.rows[key] = {str(c): _decode(v) for c, v in row.items()}  # pyright: ignore[reportUnknownVariableType]
            else:
                snap.rows.pop(key, None)
    return snap


# The schema SQL comes from the server. A replay runs only statements that
# make a table or an index, and the authorizer refuses each other action (for
# example ATTACH, which can write a file anywhere, or a trigger).
_SCHEMA_SQL = re.compile(r"\s*CREATE\s+(TABLE|(UNIQUE\s+)?INDEX)\s", re.IGNORECASE)
_PRAGMAS = {
    "page_size",
    "auto_vacuum",
    "journal_mode",
    "user_version",
    "table_info",
    "wal_checkpoint",
}
_ALLOWED = {
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_TRANSACTION,
    # SQLite changes `sqlite_master` when it makes a table or an index.
    sqlite3.SQLITE_UPDATE,
}


def _authorize(
    action: int, arg1: str | None, arg2: str | None, db: str | None, _: str | None
) -> int:
    if db not in (None, "main"):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        return sqlite3.SQLITE_OK if arg1 in _PRAGMAS else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_UPDATE and arg1 != "sqlite_master":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _ALLOWED else sqlite3.SQLITE_DENY


def write(snap: Snapshot, path: Path) -> None:
    """Write a new database at `path` (which must not exist) with the
    pragmas, the schema and the rows of `snap`. Values go in as parameters.
    Raise `ValueError` for a schema statement that does not make a table or
    an index, and `sqlite3.DatabaseError` for an action that the authorizer
    refuses."""
    schema = snap.schema
    statements = schema.get("sql")
    if not statements or not isinstance(statements, list):
        raise ValueError("the row log has no schema")
    for sql in statements:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(sql, str) or not _SCHEMA_SQL.match(sql):
            raise ValueError(
                f"the row log has a schema statement that is not allowed: {sql!r:.80}"
            )
    db = sqlite3.connect(path, isolation_level=None)
    db.set_authorizer(_authorize)
    try:
        db.execute(f"PRAGMA page_size = {int(schema.get('page_size', 4096))}")
        db.execute(f"PRAGMA auto_vacuum = {int(schema.get('auto_vacuum', 0))}")
        db.execute("PRAGMA journal_mode = wal")
        db.execute("BEGIN")
        for sql in statements:  # pyright: ignore[reportUnknownVariableType]
            db.execute(str(sql))  # pyright: ignore[reportUnknownArgumentType]
        for (table, key), row in sorted(snap.rows.items()):
            pk = _primary_key(db, table)
            cols = dict(row)
            if pk is None:
                cols["rowid"] = json.loads(key)
            names = ",".join(_quote(c) for c in cols)
            marks = ",".join("?" * len(cols))
            db.execute(
                f"INSERT INTO {_quote(table)} ({names}) VALUES ({marks})",
                list(cols.values()),
            )
        db.execute(f"PRAGMA user_version = {int(schema.get('user_version', 0))}")
        db.execute("COMMIT")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def same(a: Snapshot, b: Snapshot) -> bool:
    return a.schema == b.schema and a.rows == b.rows


# --- The local log -----------------------------------------------------------------


def _stamp(db: Path) -> list[int]:
    out: list[int] = []
    for part in (db, Path(f"{db}-wal")):
        try:
            st = part.stat()
        except OSError:
            out += [0, 0]
            continue
        out += [st.st_size, st.st_mtime_ns]
    return out


class RowLog:
    """The local row log of one database, and the hash of each row that the
    log holds. The hashes are in a file next to the log; if that file is lost
    or does not match the log, a replay of the log gives them again."""

    def __init__(self, db: Path, log: Path) -> None:
        self.db = db
        self.log = log
        self.hashes_path = log.with_name(log.name + ".hashes")

    def _load(self) -> tuple[list[int], str, dict[str, str]] | None:
        try:
            body = json.loads(self.hashes_path.read_text())
            size = self.log.stat().st_size
        except (OSError, ValueError):
            return None
        if not isinstance(body, dict) or body.get("log_size") != size:  # pyright: ignore[reportUnknownMemberType]
            return None
        return body["stamp"], body["schema"], body["rows"]  # pyright: ignore[reportUnknownVariableType]

    def _save(self, stamp: list[int], schema: str, rows: dict[str, str]) -> None:
        body = {
            "log_size": self.log.stat().st_size,
            "stamp": stamp,
            "schema": schema,
            "rows": rows,
        }
        _atomic(self.hashes_path, json.dumps(body).encode())

    @staticmethod
    def _hashes(snap: Snapshot) -> tuple[str, dict[str, str]]:
        rows = {
            f"{t}\x00{k}": _hash(_put(t, json.loads(k), r))
            for (t, k), r in snap.rows.items()
        }
        return _hash({"op": "schema", **snap.schema}), rows

    def update(self, force: bool = False) -> bool:
        """Append the changes of the database since the last update. Return
        True if the log changed. Without `force`, do nothing if the database
        and its WAL did not change size or mtime."""
        stamp = _stamp(self.db)
        if stamp[:2] == [0, 0]:
            return False
        known = self._load()
        if known is not None and known[0] == stamp and not force:
            return False
        snap = read(self.db)
        if known is None:
            data = self.log.read_bytes() if self.log.exists() else b""
            schema_hash, hashes = self._hashes(replay(data)) if data else ("", {})
        else:
            _, schema_hash, hashes = known
        new_schema, new_hashes = self._hashes(snap)
        lines: list[bytes] = []
        if new_schema != schema_hash:
            lines.append(_line({"op": "schema", **snap.schema}))
        for (table, key), row in sorted(snap.rows.items()):
            name = f"{table}\x00{key}"
            if hashes.get(name) != new_hashes[name]:
                lines.append(_line(_put(table, json.loads(key), row)))
        for name in sorted(set(hashes) - set(new_hashes)):
            table, key = name.split("\x00", 1)
            lines.append(_line({"op": "del", "table": table, "key": json.loads(key)}))
        self.log.parent.mkdir(parents=True, exist_ok=True)
        if lines:
            with open(self.log, "ab") as f:
                f.write(b"".join(lines))
                f.flush()
                os.fsync(f.fileno())
        elif not self.log.exists():
            self.log.touch()
        if self._too_large(snap):
            _atomic(self.log, dump(snap))
        self._save(stamp, new_schema, new_hashes)
        return bool(lines)

    def _too_large(self, snap: Snapshot) -> bool:
        size = self.log.stat().st_size
        if size <= COMPACT_MIN:
            return False
        snapshot = sum(len(_line(r)) for r in snap.records())
        return size > COMPACT_RATIO * snapshot

    def adopt(self, data: bytes) -> None:
        """Record the hashes of `data`, the local log after a restore. The
        next update reads the database: a restore can change it (the
        workspace), and the log must get that change."""
        schema, rows = self._hashes(replay(data))
        self._save([], schema, rows)


def _atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hyperspace-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- The workspace of a conversation (R-7) -----------------------------------------
#
# agy keeps the conversation id in field 6 and the workspace URI in field 7 and
# in field 1 (a message whose field 1 is the URI) of the protobuf in
# `trajectory_metadata_blob` (measured with agy 1.5.22).

_META_TABLE = "trajectory_metadata_blob"
_ID_FIELD = 6
_URI_FIELD = 7
_WORKSPACE_FIELD = 1
_PROJECT_FIELD = 18


def _varint(b: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        if i >= len(b) or shift > 63:
            raise ValueError("bad varint")
        c = b[i]
        i += 1
        n |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            return n, i


def _enc_varint(n: int) -> bytes:
    if n < 0:
        raise ValueError("a varint cannot be negative")
    out = bytearray()
    while True:
        c = n & 0x7F
        n >>= 7
        out.append(c | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _fields(b: bytes) -> list[tuple[int, bytes, bytes | None]]:
    """The top-level fields of a protobuf message: (number, raw bytes of the
    field, payload of a length-delimited field or None)."""
    out: list[tuple[int, bytes, bytes | None]] = []
    i = 0
    while i < len(b):
        start = i
        key, i = _varint(b, i)
        num, wire = key >> 3, key & 7
        payload: bytes | None = None
        if wire == 0:
            _, i = _varint(b, i)
        elif wire == 1:
            i += 8
        elif wire == 2:
            size, i = _varint(b, i)
            payload = b[i : i + size]
            i += size
        elif wire == 5:
            i += 4
        else:
            raise ValueError(f"unknown wire type {wire}")
        if i > len(b):
            raise ValueError("truncated protobuf")
        out.append((num, b[start:i], payload))
    return out


def _ld(num: int, payload: bytes) -> bytes:
    return _enc_varint(num << 3 | 2) + _enc_varint(len(payload)) + payload


def _meta(snap: Snapshot) -> tuple[Key, dict[str, Value], bytes] | None:
    for key, row in snap.rows.items():
        if key[0] == _META_TABLE and isinstance(row.get("data"), bytes):
            data = row["data"]
            assert isinstance(data, bytes)
            return key, row, data
    return None


def _string_field(snap: Snapshot, number: int) -> str | None:
    found = _meta(snap)
    if found is None:
        return None
    try:
        fields = _fields(found[2])
    except ValueError:
        return None
    for num, _, payload in fields:
        if num == number and payload is not None:
            return payload.decode(errors="replace")
    return None


def workspace_uri(snap: Snapshot) -> str | None:
    """The workspace URI that the conversation records, or None."""
    return _string_field(snap, _URI_FIELD)


def project(snap: Snapshot) -> str | None:
    """The project of the conversation, or None."""
    return _string_field(snap, _PROJECT_FIELD)


def set_workspace(snap: Snapshot, session_id: str, uri: str) -> bool:
    """Write `uri` as the workspace of the conversation in `snap`. Return
    False, with no change, if the protobuf does not have the layout of agy
    1.5.22 (field 6 is the conversation id)."""
    found = _meta(snap)
    if found is None:
        return False
    key, row, data = found
    try:
        fields = _fields(data)
    except ValueError:
        return False
    if not any(n == _ID_FIELD and p == session_id.encode() for n, _, p in fields):
        return False
    value = uri.encode()
    workspace = _ld(_WORKSPACE_FIELD, _ld(1, value) + _ld(3, b""))
    out = bytearray()
    seen: set[int] = set()
    for num, raw, _ in fields:
        if num == _WORKSPACE_FIELD:
            out += workspace
        elif num == _URI_FIELD:
            out += _ld(_URI_FIELD, value)
        else:
            out += raw
        seen.add(num)
    if _WORKSPACE_FIELD not in seen:
        out[:0] = workspace
    if _URI_FIELD not in seen:
        out += _ld(_URI_FIELD, value)
    snap.rows[key] = {**row, "data": bytes(out)}
    return True


# --- Forks (R-13) ------------------------------------------------------------------
#
# agy's `/fork` copies the database under a new id. `fork` below makes the
# same changes (R-13, measured with agy 1.5.22). `/rewind` also adds a
# `parent_references` row, but that row names the conversation itself.

_TRAJECTORY_TABLE = "trajectory_meta"
_PARENTS_TABLE = "parent_references"
_STEPS_TABLE = "steps"
_CREATED_FIELD = 2
_UUID_FIELD = 3
# The fields of a `parent_references` row: the `trajectory_id` of the
# source, the index of the last step that the copy keeps, and the source id.
_PARENT_TRAJECTORY_FIELD = 1
_PARENT_STEP_FIELD = 2
_PARENT_ID_FIELD = 6
# Fields 3, 4 and 5 of a `parent_references` row. agy 1.5.22 wrote these
# values in each row of a `/fork` and of a `/rewind`; their meaning is not
# known.
_PARENT_CONSTANTS = ((3, 4), (4, 15), (5, 2))
_UUID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _vfield(num: int, value: int) -> bytes:
    """A varint field, or no bytes for 0: proto3 does not write a field that
    has the value 0."""
    return _enc_varint(num << 3) + _enc_varint(value) if value else b""


def parent_ids(rows: Iterable[tuple[Value, ...]]) -> list[str]:
    """The conversation ids (field 6) in `parent_references` rows."""
    out: list[str] = []
    for (data,) in rows:
        if not isinstance(data, bytes):
            continue
        try:
            fields = _fields(data)
        except ValueError:
            continue
        for num, _, payload in fields:
            if num == _PARENT_ID_FIELD and payload is not None:
                out.append(payload.decode(errors="replace"))
    return out


def read_parent_ids(path: Path) -> list[str]:
    """The conversation ids of the `parent_references` rows of a database,
    oldest first. Raise `sqlite3.Error` if the database or
    the table cannot be read."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=_TIMEOUT)
    try:
        return parent_ids(
            db.execute(f"SELECT data FROM {_quote(_PARENTS_TABLE)} ORDER BY idx")
        )
    finally:
        db.close()


def forked_from(ids: list[str], session_id: str) -> str | None:
    """The conversation that `session_id` is a fork of: the id of the last
    `parent_references` row that names a different conversation. A row of a
    rewind names the conversation itself. The earlier rows, which a fork
    copies from its source, name the ancestors of the source."""
    for found in reversed(ids):
        if found != session_id:
            return found
    return None


def _int_keys(snap: Snapshot, table: str) -> list[int]:
    """The keys of `table` that are indexes. The keys come from the server,
    so a key that is not a non-negative integer is ignored."""
    keys: list[int] = []
    for t, key in snap.rows:
        value = json.loads(key) if t == table else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            keys.append(value)
    return keys


def fork(snap: Snapshot, old_id: str, new_id: str) -> bool:
    """Change `snap`, a copy of the database of `old_id`, into the database
    of its fork `new_id`, as agy's `/fork` does. The `steps` rows do not
    change. Return False, with no change, if the database does not have the
    layout of agy 1.5.22."""
    found = _meta(snap)
    trajectories = [k for k in snap.rows if k[0] == _TRAJECTORY_TABLE]
    if found is None or len(trajectories) != 1:
        return False
    old_key = trajectories[0]
    trajectory = snap.rows[old_key]
    source_trajectory = trajectory.get("trajectory_id")
    if (
        trajectory.get("cascade_id") != old_id
        or not isinstance(source_trajectory, str)
        or json.loads(old_key[1]) != source_trajectory
    ):
        return False
    key, row, data = found
    try:
        fields = _fields(data)
    except ValueError:
        return False
    if not any(n == _ID_FIELD and p == old_id.encode() for n, _, p in fields):
        return False

    now = time.time_ns()
    created = _vfield(1, now // 10**9) + _vfield(2, now % 10**9)
    out = bytearray()
    for num, raw, payload in fields:
        if num == _ID_FIELD:
            out += _ld(_ID_FIELD, new_id.encode())
        elif num == _CREATED_FIELD and payload is not None:
            out += _ld(_CREATED_FIELD, created)
        elif num == _UUID_FIELD and payload is not None and _UUID.fullmatch(payload):
            out += _ld(_UUID_FIELD, str(uuid.uuid4()).encode())
        else:
            out += raw
    snap.rows[key] = {**row, "data": bytes(out)}

    new_trajectory = str(uuid.uuid4())
    del snap.rows[old_key]
    snap.rows[_key(_TRAJECTORY_TABLE, new_trajectory)] = {
        **trajectory,
        "trajectory_id": new_trajectory,
        "cascade_id": new_id,
    }

    reference = (
        _ld(_PARENT_TRAJECTORY_FIELD, source_trajectory.encode())
        + _vfield(_PARENT_STEP_FIELD, max(_int_keys(snap, _STEPS_TABLE), default=0))
        + b"".join(_vfield(n, v) for n, v in _PARENT_CONSTANTS)
        + _ld(_PARENT_ID_FIELD, old_id.encode())
    )
    index = max(_int_keys(snap, _PARENTS_TABLE), default=-1) + 1
    snap.rows[_key(_PARENTS_TABLE, index)] = {"idx": index, "data": reference}
    return True
