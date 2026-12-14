# vim: filetype=python
"""The row log of an agy conversation database (see "The row log" in the
agy restore spec): updates, deletes, schema changes, compaction, lost
hashes, the replay, and the workspace edit."""

import json
import sqlite3
from pathlib import Path

import pytest

from agy_db_fixture import add_step, ld, make_db, rewind
from hyperspace_client.builtin.agy import db as agy_db
from hyperspace_client.builtin.agy.db import RowLog

SID = "4444bddc-7a7d-4e46-babf-0af101212e59"


def records(log: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in log.read_bytes().splitlines()]


def test_log_follows_the_database(tmp_path: Path) -> None:
    db = tmp_path / "conversations" / f"{SID}.db"
    make_db(db, SID, "/w/one")
    rows = RowLog(db, tmp_path / "state" / "db.jsonl")
    assert rows.update()
    first = records(rows.log)
    assert first[0]["op"] == "schema"
    assert first[0]["user_version"] == 1
    assert first[0]["page_size"] == 32768
    assert {r["op"] for r in first[1:]} == {"put"}
    # No change: no read, no record.
    assert not rows.update()
    size = rows.log.stat().st_size
    add_step(db, SID, 2)
    assert rows.update()
    new = records(rows.log)[len(first) :]
    # The new step and the changed generation row only.
    assert sorted((r["table"], r["key"]) for r in new) == [
        ("gen_metadata", 0),
        ("steps", 2),
    ]
    assert rows.log.read_bytes()[:size] == b"".join(
        json.dumps(r, separators=(",", ":"), sort_keys=True).encode() + b"\n"
        for r in first
    )
    rewind(db, 1)
    assert rows.update()
    dels = [r for r in records(rows.log) if r["op"] == "del"]
    assert sorted((r["table"], r["key"]) for r in dels if r["table"] == "steps") == [
        ("steps", 1),
        ("steps", 2),
    ]
    assert agy_db.same(agy_db.replay(rows.log.read_bytes()), agy_db.read(db))


def test_forced_read(tmp_path: Path) -> None:
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    rows = RowLog(db, tmp_path / "db.jsonl")
    rows.update()
    add_step(db, SID, 5)
    # A change that the size and mtime do not show (for example, in the
    # resolution of the mtime): only a forced read sees it.
    body = json.loads(rows.hashes_path.read_text())
    body["stamp"] = agy_db._stamp(db)  # pyright: ignore[reportPrivateUsage]
    rows.hashes_path.write_text(json.dumps(body))
    assert not rows.update()
    size = rows.log.stat().st_size
    assert rows.update(force=True)
    new = [json.loads(line) for line in rows.log.read_bytes()[size:].splitlines()]
    assert [(r["table"], r["key"]) for r in new] == [("gen_metadata", 0), ("steps", 5)]


def test_lost_hashes_come_from_the_log(tmp_path: Path) -> None:
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    rows = RowLog(db, tmp_path / "db.jsonl")
    rows.update()
    rows.hashes_path.unlink()
    add_step(db, SID, 5)
    assert rows.update()
    [new] = records(rows.log)[-1:]
    assert (new["table"], new["key"]) == ("steps", 5)
    # Hashes of a different log length are not used either.
    with open(rows.log, "ab") as f:
        f.write(b'{"op":"del","table":"steps","key":5}\n')
    add_step(db, SID, 6)
    rows.update()
    tail = records(rows.log)[-2:]
    assert [(r["op"], r["key"]) for r in tail] == [("put", 5), ("put", 6)]


def test_schema_change_and_unknown_tables(tmp_path: Path) -> None:
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    rows = RowLog(db, tmp_path / "db.jsonl")
    rows.update()
    conn = sqlite3.connect(db)
    # A table with no primary key uses the rowid.
    conn.execute("CREATE TABLE extra (a text, b blob)")
    conn.execute("INSERT INTO extra VALUES ('x', x'00ff')")
    conn.commit()
    conn.close()
    rows.update()
    schemas = [r for r in records(rows.log) if r["op"] == "schema"]
    assert len(schemas) == 2
    snap = agy_db.replay(rows.log.read_bytes())
    out = tmp_path / "out.db"
    agy_db.write(snap, out)
    assert agy_db.same(agy_db.read(out), agy_db.read(db))
    conn = sqlite3.connect(out)
    assert conn.execute("SELECT rowid, a, b FROM extra").fetchall() == [
        (1, "x", b"\x00\xff")
    ]
    assert conn.execute("PRAGMA user_version").fetchone() == (1,)
    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert conn.execute("PRAGMA page_size").fetchone() == (32768,)
    conn.close()
    assert not Path(f"{out}-wal").exists()


def test_replay_skips_an_incomplete_line(tmp_path: Path) -> None:
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    rows = RowLog(db, tmp_path / "db.jsonl")
    rows.update()
    data = rows.log.read_bytes()
    assert agy_db.same(agy_db.replay(data + b'{"op":"del","tab'), agy_db.read(db))
    with pytest.raises(ValueError):
        agy_db.write(agy_db.Snapshot(), tmp_path / "empty.db")


def test_compaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_db, "COMPACT_MIN", 1000)
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None, steps=1)
    rows = RowLog(db, tmp_path / "db.jsonl")
    rows.update()
    inode = rows.log.stat().st_ino
    for _ in range(20):
        # The same rows change again and again.
        rewind(db, 0)
        add_step(db, SID, 0)
        rows.update()
        if rows.log.stat().st_ino != inode:
            break
    else:
        pytest.fail("no compaction")
    assert records(rows.log)[0]["op"] == "schema"
    assert not any(r["op"] == "del" for r in records(rows.log))
    assert agy_db.same(agy_db.replay(rows.log.read_bytes()), agy_db.read(db))
    # The hashes follow the new log.
    assert not rows.update()


def test_adopt(tmp_path: Path) -> None:
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    rows = RowLog(db, tmp_path / "a" / "db.jsonl")
    rows.update()
    other = RowLog(db, tmp_path / "b" / "db.jsonl")
    other.log.parent.mkdir()
    other.log.write_bytes(rows.log.read_bytes())
    other.adopt(rows.log.read_bytes())
    # The first update reads the database, and finds no change.
    assert not other.update()
    assert other.log.read_bytes() == rows.log.read_bytes()
    add_step(db, SID, 9)
    assert other.update()


def test_set_workspace() -> None:
    snap = agy_db.Snapshot()
    key = ("trajectory_metadata_blob", '"main"')
    blob = ld(2, b"\x08\x01") + ld(6, SID.encode()) + ld(18, b"p")
    snap.rows[key] = {"id": "main", "data": blob}
    assert agy_db.workspace_uri(snap) is None
    assert agy_db.set_workspace(snap, SID, "file:///new/place")
    assert agy_db.workspace_uri(snap) == "file:///new/place"
    data = snap.rows[key]["data"]
    assert isinstance(data, bytes)
    assert data.startswith(ld(1, ld(1, b"file:///new/place") + ld(3, b"")))
    assert ld(18, b"p") in data
    # A second change replaces the fields in place.
    assert agy_db.set_workspace(snap, SID, "file:///other")
    data = snap.rows[key]["data"]
    assert isinstance(data, bytes)
    assert data.count(b"file://") == 2
    assert agy_db.workspace_uri(snap) == "file:///other"
    # A different conversation id: a format that the adapter does not know.
    assert not agy_db.set_workspace(snap, "f1ab4b11-2868-4837-96a7-0aad23e09f95", "x")
    bad = agy_db.Snapshot(rows={key: {"id": "main", "data": b"\x0a\xff"}})
    assert not agy_db.set_workspace(bad, SID, "file:///x")


@pytest.mark.parametrize(
    "sql",
    [
        "ATTACH DATABASE '{victim}' AS x",
        "CREATE TABLE t (a)",  # allowed alone; with the next ones below
        "CREATE TRIGGER g AFTER INSERT ON steps BEGIN DELETE FROM steps; END",
        "CREATE TABLE x.t (a)",
        "CREATE TABLE t (a); ATTACH DATABASE '{victim}' AS x",
        "CREATE VIEW v AS SELECT 1",
        "CREATE TABLE t AS SELECT load_extension('x')",
    ],
)
def test_replay_runs_only_table_and_index_statements(tmp_path: Path, sql: str) -> None:
    """The schema SQL of a log comes from the server: a replay refuses each
    statement that could write outside the new database or change it."""
    victim = tmp_path / "victim"
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    snap = agy_db.read(db)
    snap.schema["sql"] = [*snap.schema["sql"], sql.format(victim=victim)]
    out = tmp_path / "out.db"
    if sql == "CREATE TABLE t (a)":
        agy_db.write(snap, out)
        return
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        agy_db.write(snap, out)
    assert not victim.exists()


def _fields(data: object) -> dict[int, bytes]:
    """The fields of a protobuf, with the raw bytes of each field."""
    assert isinstance(data, bytes)
    return {num: raw for num, raw, _ in agy_db._fields(data)}  # pyright: ignore[reportPrivateUsage]


def test_fork(tmp_path: Path) -> None:
    """The database of a fork has the changes that agy's `/fork` makes
    (R-13)."""
    new = "f1ab4b11-2868-4837-96a7-0aad23e09f95"
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, "/w/one", steps=3)
    source = agy_db.read(db)
    snap = agy_db.read(db)
    assert agy_db.fork(snap, SID, new)
    [(_, old_key)] = [k for k in source.rows if k[0] == "trajectory_meta"]
    [(_, new_key)] = [k for k in snap.rows if k[0] == "trajectory_meta"]
    assert new_key != old_key
    trajectory = snap.rows[("trajectory_meta", new_key)]
    assert trajectory["cascade_id"] == new
    assert trajectory["trajectory_id"] == json.loads(new_key)
    key = ("trajectory_metadata_blob", '"main"')
    before, after = _fields(source.rows[key]["data"]), _fields(snap.rows[key]["data"])
    assert after[6] == ld(6, new.encode())
    assert after[2] != before[2]
    assert after[3] != before[3] and len(after[3]) == len(before[3])
    assert after[1] == before[1] and after[7] == before[7] and after[18] == before[18]
    # The steps do not change: they still name the source.
    assert {k: r for k, r in snap.rows.items() if k[0] == "steps"} == {
        k: r for k, r in source.rows.items() if k[0] == "steps"
    }
    # The row of the fork, with the layout that agy 1.5.22 writes: the
    # source trajectory, the last step (2), fields 3 to 5, the source id.
    reference = snap.rows[("parent_references", "0")]
    assert reference["idx"] == 0
    assert reference["data"] == (
        ld(1, json.loads(old_key).encode())
        + b"\x10\x02\x18\x04\x20\x0f\x28\x02"
        + ld(6, SID.encode())
    )
    out = tmp_path / f"{new}.db"
    agy_db.write(snap, out)
    assert agy_db.read_parent_ids(out) == [SID]
    assert agy_db.forked_from(agy_db.read_parent_ids(out), new) == SID
    # A fork of the fork adds a row after the copied row.
    third = "0c6d8f52-35a4-4a8e-9a39-5c0d6b0e8d9f"
    assert agy_db.fork(snap, new, third)
    agy_db.write(snap, tmp_path / f"{third}.db")
    ids = agy_db.read_parent_ids(tmp_path / f"{third}.db")
    assert ids == [SID, new]
    assert agy_db.forked_from(ids, third) == new


def test_fork_refuses_an_unknown_layout(tmp_path: Path) -> None:
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None)
    snap = agy_db.read(db)
    other = "f1ab4b11-2868-4837-96a7-0aad23e09f95"
    assert not agy_db.fork(snap, other, SID)
    assert agy_db.same(snap, agy_db.read(db))
    del snap.rows[("trajectory_metadata_blob", '"main"')]
    assert not agy_db.fork(snap, SID, other)


def test_fork_ignores_keys_that_are_not_indexes(tmp_path: Path) -> None:
    """The row log comes from the server: a negative or boolean key does not
    go into the protobuf of the new row."""
    db = tmp_path / f"{SID}.db"
    make_db(db, SID, None, steps=0)
    snap = agy_db.read(db)
    snap.rows[("steps", "-1")] = {"idx": -1}
    snap.rows[("steps", "true")] = {"idx": 1}
    snap.rows[("parent_references", "-5")] = {"idx": -5, "data": b""}
    assert agy_db.fork(snap, SID, "f1ab4b11-2868-4837-96a7-0aad23e09f95")
    reference = snap.rows[("parent_references", "0")]["data"]
    assert isinstance(reference, bytes)
    # No step index (field 2) for a database with no real step.
    assert set(_fields(reference)) == {1, 3, 4, 5, 6}
    with pytest.raises(ValueError, match="negative"):
        agy_db._enc_varint(-1)  # pyright: ignore[reportPrivateUsage]


def test_forked_from() -> None:
    other = "f1ab4b11-2868-4837-96a7-0aad23e09f95"
    assert agy_db.forked_from([], SID) is None
    # A rewind names the conversation itself.
    assert agy_db.forked_from([SID], SID) is None
    assert agy_db.forked_from([other, SID], SID) == other
    assert agy_db.forked_from(["grand", other, SID], SID) == other
