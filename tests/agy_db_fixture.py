# vim: filetype=python
"""A database with the layout of an agy 1.5.22 conversation (R-3 in the agy
restore spec): WAL mode, pages of 32 KiB, incremental auto-vacuum,
`user_version` 1, tables with backticks, and the conversation id and the
workspace in the protobuf of `trajectory_metadata_blob` (R-7)."""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

SCHEMA = [
    (
        "CREATE TABLE `trajectory_meta` (`trajectory_id` text,`cascade_id` text,"
        "`trajectory_type` integer,`source` integer,PRIMARY KEY (`trajectory_id`))"
    ),
    (
        "CREATE TABLE `steps` (`idx` integer,`step_type` integer NOT NULL DEFAULT 0,"
        "`status` integer NOT NULL DEFAULT 0,`has_subtrajectory` numeric NOT NULL"
        " DEFAULT false,`metadata` blob,`step_payload` blob,PRIMARY KEY (`idx`))"
    ),
    "CREATE INDEX `idx_steps_status` ON `steps`(`status`)",
    (
        "CREATE TABLE `gen_metadata` (`idx` integer,`data` blob,`size` integer NOT"
        " NULL DEFAULT 0,PRIMARY KEY (`idx`))"
    ),
    "CREATE TABLE `parent_references` (`idx` integer,`data` blob,PRIMARY KEY (`idx`))",
    (
        'CREATE TABLE `trajectory_metadata_blob` (`id` text DEFAULT "main",`data`'
        " blob,PRIMARY KEY (`id`))"
    ),
]


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        c = n & 0x7F
        n >>= 7
        out.append(c | (0x80 if n else 0))
        if not n:
            return bytes(out)


def ld(num: int, payload: bytes) -> bytes:
    return _varint(num << 3 | 2) + _varint(len(payload)) + payload


def metadata_blob(sid: str, workspace: str | None) -> bytes:
    """The protobuf of agy: a timestamp (field 2), an id (3), the
    conversation id (6), the workspace (1 and 7) and the project (18)."""
    out = b""
    if workspace is not None:
        out += ld(1, ld(1, f"file://{workspace}".encode()) + ld(3, b""))
    out += ld(2, b"\x08\x93\xb0\xf4\xd8\x06")
    out += ld(3, str(uuid.uuid4()).encode())
    out += ld(6, sid.encode())
    if workspace is not None:
        out += ld(7, f"file://{workspace}".encode())
    out += ld(18, b"default-cli-project")
    return out


def make_db(path: Path, sid: str, workspace: str | None, steps: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA page_size = 32768")
    db.execute("PRAGMA auto_vacuum = 2")
    db.execute("PRAGMA journal_mode = wal")
    for sql in SCHEMA:
        db.execute(sql)
    db.execute(
        "INSERT INTO trajectory_meta VALUES (?, ?, 4, 17)", (str(uuid.uuid4()), sid)
    )
    db.execute(
        "INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
        (metadata_blob(sid, workspace),),
    )
    db.execute("INSERT INTO gen_metadata VALUES (0, ?, 0)", (b"\x0a\x03gen" * 50,))
    db.execute("PRAGMA user_version = 1")
    db.close()
    for i in range(steps):
        add_step(path, sid, i)


def add_step(path: Path, sid: str, idx: int) -> None:
    """Add a step, and change the first generation row, as a turn of agy
    does (R-4)."""
    db = sqlite3.connect(path, isolation_level=None)
    db.execute(
        "INSERT INTO steps VALUES (?, 14, 3, 0, ?, ?)",
        (idx, ld(1, sid.encode()), ld(2, f"step {idx}".encode()) * 20),
    )
    db.execute("UPDATE gen_metadata SET size = size + 1 WHERE idx = 0")
    db.close()


def rewind(path: Path, keep: int) -> None:
    """Delete the steps from `keep` on and replace the trajectory row, as
    `/rewind` does (R-4)."""
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("DELETE FROM steps WHERE idx >= ?", (keep,))
    sid = db.execute("SELECT cascade_id FROM trajectory_meta").fetchone()[0]
    db.execute("DELETE FROM trajectory_meta")
    db.execute(
        "INSERT INTO trajectory_meta VALUES (?, ?, 4, 17)", (str(uuid.uuid4()), sid)
    )
    db.close()
