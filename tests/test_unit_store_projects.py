# vim: filetype=python
"""Projects in the store: project events and their conditional writes, the
cycle and root checks, the root pointer and its hand-off, the project
fields of the state and the list, the `project` filter, the root entry, the
project of a launch, the purge, the migration, and the repair after a
rollback."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hyperspace_protocol import (
    ROOT,
    ProjectRequest,
    RootRequest,
    StatusRequest,
    validate_launch_request,
    validate_project_request,
    validate_root_request,
)
from store import (
    _MIGRATIONS,
    NotFound,
    SessionKey,
    StaleProject,
    StaleRoot,
    Store,
    StoreError,
    Writer,
)

ACCOUNT = "acct"
HARNESS = "claude-code"
LAPTOP = Writer(ACCOUNT, "laptop", "/home/user/project")


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data", clock=Clock())
    s.register_host(ACCOUNT, "agent-1", {})
    s.register_host(ACCOUNT, "laptop", {})
    yield s
    s.close()


def key(sid: str) -> SessionKey:
    return SessionKey(ACCOUNT, HARNESS, sid)


def make(store: Store, sid: str, writer: Writer = LAPTOP, **meta: Any) -> None:
    store.add_metadata(key(sid), writer, {"title": f"title {sid}", **meta})


def move(
    store: Store,
    sid: str,
    project: str,
    base: int | None = None,
    host: str = "laptop",
    scope: str = "all",
    note: str | None = None,
) -> dict[str, Any]:
    if base is None:
        base = state(store, sid)["project"]["seq"]
    body: ProjectRequest = {
        "project": project,
        "source_kind": "agent",
        "source_session": "caller",
        "base_seq": base,
    }
    if note is not None:
        body["note"] = note
    return dict(store.add_project(key(sid), host, scope, body))  # type: ignore[arg-type]


def set_status(store: Store, sid: str, status: str) -> None:
    seq = state(store, sid).get("status", {}).get("seq", 0)
    request: StatusRequest = {
        "status": status,  # type: ignore[typeddict-item]
        "source_kind": "user",
        "explicit": True,
        "base_seq": seq,
    }
    if status == "ready":
        request["reason"] = "idle"
    if status == "waiting":
        request["wake"] = "message"
    store.add_status(key(sid), "laptop", request)


def set_root(store: Store, sid: str, base: int | None = None) -> dict[str, Any]:
    if base is None:
        base = store.get_root(ACCOUNT, "laptop", "all")["seq"]
    body: RootRequest = {"session_id": sid, "source_kind": "user", "base_seq": base}
    return dict(store.set_root(ACCOUNT, "laptop", "all", body))


def state(store: Store, sid: str, host: str = "laptop", scope: str = "all") -> Any:
    return store.session_state_with_projects(key(sid), host, scope)  # type: ignore[arg-type]


def shown(store: Store, sid: str) -> str | None:
    ref = state(store, sid)["shown_under"]
    return None if ref is None else ref["session_id"]


def test_the_default_project_and_its_fields(store: Store) -> None:
    make(store, "p")
    make(store, "s", links={"origin": "p"})
    body = state(store, "s")
    assert body["project"] == {"project": "p", "rule": "origin", "seq": 0}
    assert body["shown_under"] == {
        "harness": HARNESS,
        "session_id": "p",
        "title": "title p",
    }
    assert "via" not in body and "heir" not in body
    assert state(store, "p")["under"] == 1
    assert state(store, "p")["project"] == {
        "project": ROOT,
        "rule": "default",
        "seq": 0,
    }


def test_a_move_writes_an_event(store: Store) -> None:
    for sid in ("p", "q", "s"):
        make(store, sid)
    event = move(store, "s", "p", note="part of the migration")
    assert event["seq"] == 1 and event["project"] == "p"
    assert event["source"] == {
        "kind": "agent",
        "host": "laptop",
        "session_id": "caller",
    }
    assert event["note"] == "part of the migration"
    body = state(store, "s")
    assert body["project"]["rule"] == "event" and body["project"]["seq"] == 1
    assert body["project"]["event"] == event
    assert shown(store, "s") == "p"
    move(store, "s", "q")
    assert shown(store, "s") == "q"
    move(store, "s", ROOT)
    assert shown(store, "s") is None


def test_a_stale_base_is_refused(store: Store) -> None:
    for sid in ("p", "q", "s"):
        make(store, sid)
    move(store, "s", "p", base=0)
    with pytest.raises(StaleProject) as err:
        move(store, "s", "q", base=0)
    assert err.value.current is not None and err.value.current["project"] == "p"
    assert shown(store, "s") == "p"


def test_a_move_that_makes_a_cycle_is_refused(store: Store) -> None:
    make(store, "a")
    make(store, "b", links={"origin": "a"})
    make(store, "c", links={"origin": "b"})
    for target in ("a", "c"):
        with pytest.raises(StoreError) as err:
            move(store, "a", target)
        assert err.value.code == "cycle"
    assert state(store, "a")["project"]["seq"] == 0


def test_a_move_of_the_root_session_is_refused(store: Store) -> None:
    make(store, "r")
    make(store, "p")
    set_root(store, "r")
    with pytest.raises(StoreError) as err:
        move(store, "r", "p")
    assert err.value.code == "root"


def test_the_new_project_must_be_readable(store: Store) -> None:
    make(store, "s")
    make(store, "theirs", Writer(ACCOUNT, "agent-1", "/w"))
    for target in ("theirs", "no-such-session"):
        with pytest.raises(NotFound):
            move(store, "s", target, scope="own")
    move(store, "s", "theirs", scope="all")


def test_a_done_project_and_the_heir(store: Store) -> None:
    make(store, "p")
    make(store, "q", links={"origin": "p"})
    make(store, "s", links={"origin": "q"})
    assert state(store, "q")["under"] == 1
    set_status(store, "q", "done")
    body = state(store, "s")
    assert body["shown_under"]["session_id"] == "p"
    assert body["via"] == {"harness": HARNESS, "session_id": "q", "title": "title q"}
    assert state(store, "q")["heir"]["session_id"] == "p"
    assert state(store, "p")["under"] == 1
    set_status(store, "q", "ready")
    assert shown(store, "s") == "q"
    assert "heir" not in state(store, "q")


def test_titles_only_of_readable_sessions(store: Store) -> None:
    make(store, "theirs", Writer(ACCOUNT, "agent-1", "/w"))
    make(store, "s", links={"origin": "theirs"})
    ref = state(store, "s", host="laptop", scope="own")["shown_under"]
    assert ref == {"harness": HARNESS, "session_id": "theirs"}


def test_root_and_the_hand_off(store: Store) -> None:
    for sid in ("r1", "a"):
        make(store, sid)
    make(store, "r2", links={"origin": "r1"})
    assert store.get_root(ACCOUNT, "laptop", "all") == {"root": None, "seq": 0}
    body = set_root(store, "r1")
    assert body["root"]["session_id"] == "r1" and body["seq"] == 1
    assert body["event"]["session_id"] == "r1"
    assert state(store, "r1")["project"]["root"] is True
    assert shown(store, "a") == "r1"
    assert shown(store, "r2") == "r1"
    with pytest.raises(StaleRoot) as err:
        set_root(store, "r2", base=0)
    assert err.value.current["seq"] == 1
    set_root(store, "r2")
    # The old root shows under the new root, and the new root has no
    # project.
    old = state(store, "r1")
    assert old["project"]["project"] == ROOT and old["project"]["seq"] == 1
    assert old["project"]["event"]["note"] == "the root session is now r2"
    assert shown(store, "r1") == "r2"
    assert shown(store, "r2") is None
    assert shown(store, "a") == "r2"
    assert state(store, "r2")["under"] == 2


def test_a_done_old_root_gets_no_event(store: Store) -> None:
    make(store, "r1")
    make(store, "r2")
    make(store, "s", links={"origin": "r1"})
    set_root(store, "r1")
    set_status(store, "r1", "done")
    # A done root still is the root; its sessions show at the top level.
    assert shown(store, "s") is None
    set_root(store, "r2")
    assert state(store, "r1")["project"]["seq"] == 0
    assert shown(store, "s") == "r2"


def test_a_continued_root_is_represented_by_the_new_session(store: Store) -> None:
    make(store, "r1", links={"continued_in": "r2"})
    make(store, "r2")
    make(store, "a")
    set_root(store, "r1")
    set_status(store, "r1", "done")
    assert store.get_root(ACCOUNT, "laptop", "all")["root"]["session_id"] == "r2"
    assert shown(store, "a") == "r2"
    with pytest.raises(StoreError) as err:
        move(store, "r1", "a")
    assert err.value.code == "root"


def test_setting_the_root_needs_a_readable_session(store: Store) -> None:
    with pytest.raises(NotFound):
        set_root(store, "no-such-session")


def test_the_list_has_the_project_fields_the_filter_and_the_root(
    store: Store,
) -> None:
    make(store, "r")
    make(store, "p")
    make(store, "s", links={"origin": "p"})
    make(store, "t")
    move(store, "t", "p")
    set_root(store, "r")
    listed = {
        s["session_id"]: s["state"]
        for s in store.list_sessions(ACCOUNT, "laptop", "all", projects=True)
    }
    assert listed["s"]["shown_under"]["session_id"] == "p"
    assert listed["p"]["shown_under"]["session_id"] == "r"
    assert listed["p"]["under"] == 2
    plain = store.list_sessions(ACCOUNT, "laptop", "all")
    assert all("project" not in s["state"] for s in plain)

    def ids(project: str) -> list[str]:
        return sorted(
            s["session_id"]
            for s in store.list_sessions(ACCOUNT, "laptop", "all", project=project)
        )

    assert ids("p") == ["s", "t"]
    assert ids(ROOT) == ["p", "r"]
    assert ids("nobody") == []
    set_status(store, "r", "done")
    root = store.root_summary(ACCOUNT, "laptop", "all")
    assert root is not None and root["session_id"] == "r"
    assert root["state"]["project"]["root"] is True
    assert store.root_summary(ACCOUNT, "agent-1", "own") is None


def start(store: Store, session: SessionKey, writer: Writer) -> None:
    gen = store.create_generation(session, "transcript.jsonl", writer, "root")["id"]
    data = b"one\n"
    store.append(session, gen, writer, 0, data, hashlib.sha256(data).hexdigest(), 1)


AGENT = Writer(ACCOUNT, "agent-1", "/w")


@pytest.mark.parametrize("link_first", [True, False])
def test_a_launch_writes_its_project(store: Store, link_first: bool) -> None:
    make(store, "caller")
    make(store, "p")
    lid = store.launch(
        ACCOUNT,
        HARNESS,
        "laptop",
        {"host": "agent-1", "prompt": "x", "origin": "caller", "project": "p"},
    )["launch"]
    assert store.get_launch(ACCOUNT, HARNESS, lid)["project"] == "p"
    store.claim_launch(ACCOUNT, HARNESS, "agent-1", lid)
    if link_first:
        store.link_launch(ACCOUNT, HARNESS, "agent-1", lid, "new")
        start(store, key("new"), AGENT)
    else:
        start(store, key("new"), AGENT)
        store.link_launch(ACCOUNT, HARNESS, "agent-1", lid, "new")
    body = state(store, "new")
    assert body["project"]["rule"] == "event"
    assert body["project"]["event"]["source"] == {
        "kind": "agent",
        "host": "laptop",
        "session_id": "caller",
    }
    assert shown(store, "new") == "p"
    # A link again writes no second event.
    store.link_launch(ACCOUNT, HARNESS, "agent-1", lid, "new")
    assert state(store, "new")["project"]["seq"] == 1


def test_a_launch_project_must_be_a_session_or_root(store: Store) -> None:
    store.launch(
        ACCOUNT, HARNESS, "laptop", {"host": "agent-1", "prompt": "x", "project": ROOT}
    )
    with pytest.raises(StoreError) as err:
        store.launch(
            ACCOUNT,
            HARNESS,
            "laptop",
            {"host": "agent-1", "prompt": "x", "project": "nobody"},
        )
    assert err.value.detail == "project is not a session in the account"


def test_a_purge_removes_events_and_the_root(store: Store) -> None:
    make(store, "r")
    make(store, "p")
    make(store, "s")
    move(store, "s", "p")
    set_root(store, "p")
    set_root(store, "r")
    store.purge_session(key("r"), "test")
    # The older root event names p, but the latest one named r: no root.
    assert store.get_root(ACCOUNT, "laptop", "all")["root"] is None
    assert store.get_root(ACCOUNT, "laptop", "all")["seq"] == 2
    store.purge_session(key("p"), "test")
    body = state(store, "s")
    # The stored project stays; the path goes past the purged session.
    assert body["project"]["project"] == "p" and body["shown_under"] is None
    with closing(sqlite3.connect(store.data_dir / "index.sqlite3")) as db:
        rows = db.execute("SELECT session_id FROM project_events").fetchall()
    assert rows == [("s",)]
    # A new session with the purged id gets no events.
    make(store, "p")
    assert state(store, "p")["project"]["seq"] == 0


def test_the_migration_fills_continued_in(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    index = next(i for i, m in enumerate(_MIGRATIONS) if "project_events" in m)
    with closing(sqlite3.connect(data / "index.sqlite3")) as db:
        for migration in _MIGRATIONS[:index]:
            db.executescript(migration)
        db.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        db.execute("INSERT INTO schema_version VALUES (?)", (index,))
        for n, (sid, body) in enumerate(
            (
                ("old", {"links": {"continued_in": "new", "origin": "o"}}),
                ("new", {}),
                ("o", {}),
            ),
            start=1,
        ):
            db.execute(
                "INSERT INTO sessions (id, account, harness, session_id, created, "
                "metadata, origin, status) "
                "VALUES (?, 'acct', 'claude-code', ?, ?, ?, ?, ?)",
                (
                    n,
                    sid,
                    f"2026-12-1{n}T00:00:00.000000Z",
                    json.dumps(body),
                    body.get("links", {}).get("origin"),
                    "done" if sid == "old" else None,
                ),
            )
            db.execute(
                "INSERT INTO metadata_events (session, host, received, body) "
                "VALUES (?, 'laptop', '2026-12-12T00:00:00.000000Z', ?)",
                (n, json.dumps(body)),
            )
        db.commit()
    with closing(Store(data)) as migrated:
        assert migrated.session_state_with_projects(key("new"), "laptop", "all")[
            "project"
        ] == {"project": "o", "rule": "continued", "seq": 0}


def test_a_restart_repairs_the_project_copies(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with closing(Store(data, clock=Clock())) as store:
        make(store, "p")
        make(store, "s")
        move(store, "s", "p")
        make(store, "t")
        move(store, "t", "p")
    # An older server purges `s` and keeps its events, and makes a new `s`.
    # It also writes copies that are not current.
    with closing(sqlite3.connect(data / "index.sqlite3", isolation_level=None)) as db:
        db.execute("DELETE FROM metadata_events")
        db.execute("DELETE FROM sessions WHERE session_id = 's'")
        db.execute("UPDATE sessions SET project = 'q' WHERE session_id = 'p'")
        db.execute("UPDATE sessions SET project = NULL WHERE session_id = 't'")
    # The start of the store repairs the index.
    Store(data, clock=Clock()).close()
    with closing(sqlite3.connect(data / "index.sqlite3")) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM project_events WHERE session_id = 's'"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT project FROM sessions WHERE session_id = 'p'"
        ).fetchone() == (None,)
        assert db.execute(
            "SELECT project FROM sessions WHERE session_id = 't'"
        ).fetchone() == ("p",)


def test_the_requests_are_checked() -> None:
    body = {"project": "p", "source_kind": "agent", "base_seq": 0, "extra": 1}
    assert validate_project_request(body) == {
        "project": "p",
        "source_kind": "agent",
        "base_seq": 0,
    }
    for bad in (
        {"project": "a b", "source_kind": "agent", "base_seq": 0},
        {"project": "p", "source_kind": "hook", "base_seq": 0},
        {"project": "p", "source_kind": "user", "base_seq": -1},
        {"project": "p", "source_kind": "user", "base_seq": 0, "note": "a\nb"},
    ):
        with pytest.raises(ValueError):
            validate_project_request(bad)
    assert validate_root_request(
        {"session_id": "r", "source_kind": "user", "base_seq": 2}
    ) == {"session_id": "r", "source_kind": "user", "base_seq": 2}
    with pytest.raises(ValueError):
        validate_root_request(
            {"session_id": ROOT, "source_kind": "user", "base_seq": 0}
        )
    assert (
        validate_launch_request({"host": "h", "prompt": "x", "project": ROOT})[
            "project"
        ]
        == ROOT
    )


def test_an_id_of_two_harnesses_needs_read_access_to_both(store: Store) -> None:
    make(store, "s", AGENT)
    store.add_metadata(SessionKey(ACCOUNT, "agy", "dup"), AGENT, {"title": "mine"})
    make(store, "dup")
    with pytest.raises(NotFound):
        move(store, "s", "dup", host="agent-1", scope="own")
    move(store, "s", "dup", host="laptop", scope="all")


def test_a_continued_in_link_counts_only_from_a_host_that_knows_the_target(
    store: Store,
) -> None:
    make(store, "p")
    make(store, "victim")
    # A host names a session of a different host as the continuation of
    # its own session, which has the project p.
    make(store, "claim", AGENT, links={"continued_in": "victim"})
    move(store, "claim", "p", host="laptop")
    assert state(store, "victim")["project"] == {
        "project": ROOT,
        "rule": "default",
        "seq": 0,
    }
    # The same link from the host of the target counts.
    make(store, "own", links={"continued_in": "victim"})
    move(store, "own", "p")
    assert state(store, "victim")["project"]["rule"] == "continued"
    assert shown(store, "victim") == "p"


def test_a_continued_in_target_of_two_harnesses_needs_both(store: Store) -> None:
    make(store, "p")
    make(store, "victim")
    # The host makes its own session with the id of the target, in a
    # different harness.
    store.add_metadata(SessionKey(ACCOUNT, "agy", "victim"), AGENT, {"title": "x"})
    make(store, "claim", AGENT, links={"continued_in": "victim"})
    move(store, "claim", "p", host="laptop")
    assert state(store, "victim")["project"]["rule"] == "default"
