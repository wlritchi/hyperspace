# vim: filetype=python
"""Follow-up sessions in the index: the copy of `links.origin` in the session
row, the `origin` filter, the migration, the repair after a rollback, and the
`origin` of a launch."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hyperspace_protocol import (
    ValidationError,
    validate_launch_request,
)
from store import (
    _MIGRATIONS,
    _RECENT,
    _SORT_KEY,
    SessionKey,
    Store,
    StoreError,
    Writer,
)

ACCOUNT = "acct"
HARNESS = "claude-code"
LAPTOP = Writer(ACCOUNT, "laptop", "/home/user/project")


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 30, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data", clock=Clock())
    yield s
    s.close()


def key(sid: str, account: str = ACCOUNT) -> SessionKey:
    return SessionKey(account, HARNESS, sid)


def ids(store: Store, **filters: object) -> list[str]:
    return [
        s["session_id"]
        for s in store.list_sessions(ACCOUNT, "laptop", "all", **filters)  # type: ignore[arg-type]
    ]


def test_an_origin_keeps_the_session_top_level(store: Store) -> None:
    store.add_metadata(key("origin"), LAPTOP, {"title": "work"})
    store.add_metadata(key("followup"), LAPTOP, {"links": {"origin": "origin"}})
    store.add_metadata(key("child"), LAPTOP, {"links": {"parent": "origin"}})
    store.add_metadata(
        key("both"), LAPTOP, {"links": {"parent": "origin", "origin": "origin"}}
    )
    assert ids(store, top_level=True) == ["followup", "origin"]
    assert ids(store, origin="origin") == ["both", "followup"]
    assert ids(store, origin="origin", top_level=True) == ["followup"]
    assert ids(store, parent="origin") == ["both", "child"]
    assert ids(store, origin="nobody") == []


def test_new_metadata_changes_the_origin(store: Store) -> None:
    store.add_metadata(key("s1"), LAPTOP, {"links": {"origin": "o1"}})
    store.add_metadata(key("s1"), LAPTOP, {"links": {"origin": "o2"}})
    assert ids(store, origin="o1") == []
    assert ids(store, origin="o2") == ["s1"]
    store.add_metadata(key("s1"), LAPTOP, {"title": "no links"})
    assert ids(store, origin="o2") == []


def test_the_origin_filter_uses_its_index(store: Store) -> None:
    rows = store._db.execute(  # pyright: ignore[reportPrivateUsage]
        f"EXPLAIN QUERY PLAN SELECT s.*, {_SORT_KEY} AS sort_key FROM sessions s "
        f"WHERE s.account = :account AND s.origin = :origin ORDER BY {_RECENT} "
        "LIMIT :limit + 1",
        {"account": ACCOUNT, "origin": "o", "limit": 50},
    ).fetchall()
    assert "sessions_origin" in " ".join(str(r["detail"]) for r in rows)


def test_the_migration_fills_the_origin(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    index = next(i for i, m in enumerate(_MIGRATIONS) if "COLUMN origin" in m)
    with closing(sqlite3.connect(data / "index.sqlite3")) as db:
        for migration in _MIGRATIONS[:index]:
            db.executescript(migration)
        db.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        db.execute("INSERT INTO schema_version VALUES (?)", (index,))
        bodies = {
            "plain": {"title": "x"},
            "followup": {"links": {"origin": "plain", "launch": "l_1"}},
            "child": {"links": {"parent": "plain", "origin": "plain"}},
            # An old server accepted links that are not strings.
            "bad-links": {"links": {"origin": "plain", "n": 7}},
            "none": None,
        }
        for n, (sid, body) in enumerate(bodies.items(), start=1):
            db.execute(
                "INSERT INTO sessions (id, account, harness, session_id, created, "
                "metadata, parent, top_level) "
                "VALUES (?, 'acct', 'claude-code', ?, ?, ?, ?, ?)",
                (
                    n,
                    sid,
                    f"2026-11-1{n}T00:00:00.000000Z",
                    None if body is None else json.dumps(body),
                    "plain" if sid == "child" else None,
                    0 if sid == "child" else 1,
                ),
            )
        db.commit()
    with closing(Store(data)) as migrated:
        rows = {
            r["session_id"]: (r["origin"], r["top_level"])
            for r in migrated._db.execute("SELECT * FROM sessions")  # pyright: ignore[reportPrivateUsage]
        }
        assert rows == {
            "plain": (None, 1),
            "followup": ("plain", 1),
            "child": ("plain", 0),
            "bad-links": (None, 1),
            "none": (None, 1),
        }
        assert ids(migrated, origin="plain") == ["child", "followup"]


def test_a_restart_repairs_the_origin_after_a_rollback(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with closing(Store(data)) as store:
        store.add_metadata(key("s1"), LAPTOP, {"title": "one"})
        store.add_metadata(key("s2"), LAPTOP, {"links": {"origin": "s1"}})
    # An older server writes metadata events and does not update the copies.
    with closing(sqlite3.connect(data / "index.sqlite3", isolation_level=None)) as db:
        for sid, body in (("s1", {"links": {"origin": "s2"}}), ("s2", {})):
            db.execute(
                "INSERT INTO metadata_events (session, host, received, body) "
                "SELECT id, 'laptop', '2026-11-30T01:00:00.000000Z', ? "
                "FROM sessions WHERE session_id = ?",
                (json.dumps(body), sid),
            )
    with closing(Store(data)) as store:
        assert ids(store, origin="s1") == []
        assert ids(store, origin="s2") == ["s1"]
        assert ids(store, top_level=True) == ["s2", "s1"]


def start(store: Store, session: SessionKey) -> None:
    gen = store.create_generation(session, "transcript.jsonl", LAPTOP, "root")["id"]
    data = b"one\n"
    store.append(session, gen, LAPTOP, 0, data, hashlib.sha256(data).hexdigest(), 1)


def test_a_launch_records_and_checks_the_origin(store: Store) -> None:
    store.register_host(ACCOUNT, "agent-1", {"kind": "runner"})
    start(store, key("origin-1"))
    start(store, key("elsewhere", account="other"))
    response = store.launch(
        ACCOUNT,
        HARNESS,
        "laptop",
        {"host": "agent-1", "prompt": "follow up", "origin": "origin-1"},
    )
    body = store.get_launch(ACCOUNT, HARNESS, response["launch"])
    assert body["origin"] == "origin-1" and "parent" not in body
    [pending] = store.pending_launches(ACCOUNT, HARNESS, "agent-1")
    assert pending["origin"] == "origin-1"
    # The origin must be a session of the account, as the parent must.
    for origin in ("no-such-session", "elsewhere"):
        with pytest.raises(StoreError) as err:
            store.launch(
                ACCOUNT,
                HARNESS,
                "laptop",
                {"host": "agent-1", "prompt": "x", "origin": origin},
            )
        assert (err.value.code, err.value.detail) == (
            "bad_request",
            "origin is not a session in the account",
        )
    # A request can have both links.
    both = store.launch(
        ACCOUNT,
        HARNESS,
        "laptop",
        {"host": "agent-1", "prompt": "x", "parent": "origin-1", "origin": "origin-1"},
    )
    body = store.get_launch(ACCOUNT, HARNESS, both["launch"])
    assert (body["parent"], body["origin"]) == ("origin-1", "origin-1")


def test_the_launch_request_checks_the_origin() -> None:
    request = {"host": "agent-1", "prompt": "x", "origin": "s1", "parent": "s2"}
    assert validate_launch_request(request) == request
    with pytest.raises(ValidationError, match="origin must be a string"):
        validate_launch_request({"host": "agent-1", "prompt": "x", "origin": 7})
    with pytest.raises(ValidationError):
        validate_launch_request({"host": "agent-1", "prompt": "x", "origin": "a b"})
