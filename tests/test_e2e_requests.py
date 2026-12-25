"""Attention requests through the HTTP API and CLI."""

import json
import sqlite3
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from _hs import Server, make_server
from hyperspace_client.api import Api, ApiError
from hyperspace_protocol import CAP_REQUESTS, RequestChange, StatusRequest
from store import SessionKey

H = "claude-code"
S = "example"
KEY = SessionKey("default", H, S)
WS = "/work"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    server = make_server(
        tmp_path / "data",
        hosts={
            "laptop": ("laptop", {"append", "read", "grant"}, "all"),
            "other": ("other", {"append", "read"}, "granted"),
            "own": ("own", {"append", "read"}, "own"),
            "reader": ("reader", {"read"}, "all"),
            "writer": ("writer", {"append"}, "all"),
            "wake": ("wake", {"wake"}, "own"),
        },
    )
    server.api("laptop").add_metadata(H, S, WS, {})
    yield server
    server.close()


def create(rid: str = "q", kind: str = "question", **extra: Any) -> RequestChange:
    return {
        "event_id": rid,
        "request_id": rid,
        "operation": "create",
        "base_revision": 0,
        "details": {
            "kind": kind,
            "prompt": "Which port?",
            "priority": "normal",
            **extra,
        },
    }


def change(op: str, revision: int, rid: str = "q", **extra: Any) -> RequestChange:
    return {
        "event_id": f"{op}-{rid}-{revision}",
        "request_id": rid,
        "operation": op,
        "base_revision": revision,
        **extra,
    }


def test_retries_and_revisions_survive_restart(tmp_path: Path) -> None:
    data = tmp_path / "server"
    first = make_server(data)
    api = first.api("laptop")
    api.add_metadata(H, S, WS, {})
    original = create(choices=["A", "B"], context="A is free.")
    opened = api.change_request(H, S, original)
    amendment = change("amend", 1, details=create(choices=["C", "D"])["details"])
    amended = api.change_request(H, S, amendment)
    assert amended["created"] == opened["created"]
    with pytest.raises(ApiError, match="409 stale_request"):
        api.change_request(H, S, change("respond", 1, choice="A"))
    with pytest.raises(ApiError, match="400 bad_request"):
        api.change_request(H, S, change("respond", 2, choice="A"))
    reply = change("respond", 2, choice="D", text="Use the spare.")
    stored = api.change_request(H, S, reply)
    assert stored["base_revision"] == 2 and stored["revision"] == 3
    assert stored["delivery"] == "pending"
    first.close()
    second = make_server(data)
    try:
        api = second.api("laptop")
        assert api.change_request(H, S, original) == opened
        assert api.change_request(H, S, amendment) == amended
        assert api.change_request(H, S, reply) == stored
        assert list(api.requests(H, S)) == []
        assert list(api.requests(H, S, "history")) == [opened, amended, stored]
        assert list(api.requests(H, S, "pending")) == [stored]
        with pytest.raises(ApiError, match="409 request_used"):
            api.change_request(H, S, {**reply, "text": "changed"})
        with pytest.raises(ApiError, match="409 request_closed"):
            api.change_request(H, S, change("withdraw", 3))
    finally:
        second.close()


def test_concurrent_replies(server: Server) -> None:
    a, b = server.api("laptop"), server.api("laptop")
    a.change_request(H, S, create())
    barrier = threading.Barrier(2)

    def respond(api: Api, text: str) -> str:
        barrier.wait(timeout=5)
        try:
            return api.change_request(
                H, S, change("respond", 1, event_id=text, text=text)
            )["state"]
        except ApiError as e:
            return e.code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(respond, [a, b], ["one", "two"])) == [
            "resolved",
            "stale_request",
        ]
    assert len(list(a.requests(H, S, "pending"))) == 1


def test_summary_and_acknowledgement(server: Server) -> None:
    api = server.api("laptop")
    event = api.add_status(
        H,
        S,
        {
            "status": "waiting",
            "wake": "local",
            "base_seq": 0,
            "source_kind": "agent",
            "explicit": True,
        },
    )
    revision = api.manifest(H, S)["revision"]
    q = api.change_request(H, S, create())
    action = create("a", "action", blocks="Test", priority="urgent")
    a = api.change_request(H, S, action)
    api.change_request(H, S, create("n", "notice", priority="urgent"))
    state = api.state(H, S)
    assert state["requests"] == {
        "outstanding": 3,
        "urgent": 2,
        "blocked": 1,
        "questions": 1,
        "actions": 1,
        "notices": 1,
        "oldest": q["created"],
        "oldest_urgent": a["created"],
        "oldest_blocked": a["created"],
    }
    manifest = api.manifest(H, S)
    assert manifest["revision"] == revision
    assert (
        manifest["state"]["requests"]
        == state["requests"]
        == api.sessions()[0]["state"]["requests"]
    )
    assert (
        api.change_request(H, S, change("acknowledge", 1, "n"))["state"] == "resolved"
    )
    assert (
        api.change_request(H, S, change("acknowledge", 1, "a"))["state"]
        == "acknowledged"
    )
    summary = api.state(H, S)["requests"]
    assert (summary["outstanding"], summary["urgent"], summary["blocked"]) == (2, 0, 1)
    assert "oldest_urgent" not in summary
    with pytest.raises(ApiError, match="already_acknowledged"):
        api.change_request(H, S, change("acknowledge", 2, "a"))
    api.change_request(
        H,
        S,
        change(
            "amend", 2, "a", details={**action["details"], "prompt": "Connect it now"}
        ),
    )
    assert api.state(H, S)["requests"]["urgent"] == 1
    api.change_request(H, S, change("complete", 3, "a"))
    api.change_request(H, S, change("resolve", 1, text="Answered in conversation"))
    assert "requests" not in api.state(H, S)
    assert api.state(H, S)["status"] == event
    assert [r["operation"] for r in api.requests(H, S, "pending")] == [
        "acknowledge",
        "acknowledge",
        "complete",
    ]


def test_access_move_fork_and_purge(server: Server) -> None:
    api = server.api("laptop")
    gen = api.create_generation(H, S, WS, "transcript.jsonl", "root")
    api.change_request(H, S, create())
    for who, expected in (
        ("other", 404),
        ("own", 404),
        ("writer", 403),
        ("wake", 403),
        ("reader", 403),
    ):
        client = server.api(who)
        with pytest.raises(ApiError, match=str(expected)):
            client.change_request(H, S, change("withdraw", 1))
        if who == "reader":
            assert len(list(client.requests(H, S))) == 1
        else:
            for sid in (S, "unknown"):
                with pytest.raises(ApiError, match=str(expected)):
                    list(client.requests(H, sid, "history"))
    assert server.api("other").sessions() == []
    api.grant(H, S, "other")
    other = server.api("other")
    other.teleport(H, S, WS, True)
    assert len(list(other.requests(H, S))) == 1
    fork = other.fork(H, S, gen["id"], 0)["session_id"]
    assert list(other.requests(H, fork, "history")) == []
    other.change_request(H, S, change("resolve", 1, text="Observed completion"))
    server.store.flush_audit()
    assert (
        server.store._db.execute(
            "SELECT count(*) FROM read_audit WHERE what='requests' AND host='reader'"
        ).fetchone()[0]
        == 1
    )
    server.store.purge_session(KEY, "test")
    api.add_metadata(H, S, WS, {})
    assert list(api.requests(H, S, "history")) == []


def test_invalid_changes_and_old_server(server: Server) -> None:
    api = server.api("laptop")
    for bad in (
        create(priority="high"),
        create(blocks=" "),
        create(choices=["a", "a"]),
        create(kind="action", choices=["x"]),
        create(kind="unknown"),
        create(context="x" * 8193),
        change("respond", True, text="answer"),
        change("respond", 1, text=" "),
        change("resolve", 1),
        change("complete", 1, choice="x"),
        change("withdraw", 1, delivery="delivered"),
    ):
        with pytest.raises(ApiError, match="400 bad_request"):
            api.change_request(H, S, bad)
    api.change_request(H, S, create())
    for bad in (
        change("complete", 1),
        change("amend", 1, details=create(kind="notice")["details"]),
    ):
        with pytest.raises(ApiError, match="400 bad_request"):
            api.change_request(H, S, bad)
    assert api.has_capability(CAP_REQUESTS)
    api._capabilities = set()
    with pytest.raises(ApiError, match="upgrade_required"):
        api.change_request(H, S, change("withdraw", 1))
    with pytest.raises(ApiError, match="upgrade_required"):
        list(api.requests(H, S))


def test_requests_page_and_withdraw(server: Server) -> None:
    api = server.api("laptop")
    for i in range(51):
        api.change_request(H, S, create(str(i)))
    assert len(list(api.requests(H, S))) == 51
    api.change_request(H, S, change("withdraw", 1, "0"))
    assert len(list(api.requests(H, S))) == 50
    assert len(list(api.requests(H, S, "history"))) == 52
    assert not list(api.requests(H, S, "pending"))


def test_cli_round_trip(
    server: Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hyperspace_client import cli

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("HYPERSPACE_URL", "http://127.0.0.1")
    monkeypatch.setenv("HYPERSPACE_TOKEN", "token")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", S)
    monkeypatch.setattr(cli, "Api", lambda *args: server.api("laptop"))

    def request(*args: str) -> Any:
        assert cli.main(["request", *args]) == 0
        return json.loads(capsys.readouterr().out)

    api = server.api("laptop")
    api.add_status(
        H,
        S,
        {
            "status": "ready",
            "reason": "idle",
            "base_seq": 0,
            "source_kind": "hook",
            "explicit": False,
        },
    )
    created = request(
        "create",
        "question",
        "Which?",
        "--context",
        "Port",
        "--choice",
        "A",
        "--event-id",
        "port",
    )
    assert request("list", "--session", S) == [created]
    assert cli.main(["done"]) == 1
    assert "resolve or withdraw" in capsys.readouterr().err
    assert request("list") == [created]
    assert cli.main(["status"]) == 0
    assert "ready:asked" in capsys.readouterr().out
    request(
        "amend",
        "port",
        "question",
        "Where?",
        "--revision",
        "1",
        "--blocks",
        "work",
        "--choice",
        "B",
    )
    assert (
        cli.main(["request", "respond", "port", "--revision", "1", "--text", "A"]) == 1
    )
    assert "stale_request" in capsys.readouterr().err
    result = request("respond", "port", "--revision", "2", "--text", "Another port")
    assert result["delivery"] == "pending"
    assert request("list", "--view", "pending") == [result]
    assert request("list") == []
    assert cli.main(["ls", "--open"]) == 0
    assert "ready:idle" in capsys.readouterr().out
    request(
        "create", "action", "Connect it", "--priority", "urgent", "--event-id", "plug"
    )
    api.add_metadata(H, "new", WS, {})
    api.change_request(H, "new", create())
    assert cli.main(["ls", "--open", "--limit", "1"]) == 0
    assert S in capsys.readouterr().out
    assert [r["session_id"] for r in request("list", "--all-sessions")] == [S, "new"]
    request("acknowledge", "plug", "--revision", "1")
    request("resolve", "plug", "--revision", "2", "--text", "Detected device")
    obsolete = request("create", "notice", "No longer needed")
    request("withdraw", obsolete["request_id"], "--revision", "1")
    assert request("list") == []


def test_execution_and_attention_are_independent(server: Server) -> None:
    from hyperspace_client.cli import status_label

    api = server.api("laptop")
    for seq, (status, fields, label) in enumerate(
        [
            ("working", {}, "working:asked"),
            ("waiting", {"wake": "message"}, "waiting:message"),
            ("ready", {"reason": "idle"}, "ready:asked"),
            ("ready", {"reason": "asked"}, "ready:asked"),
        ]
    ):
        written = api.add_status(
            H,
            S,
            {
                "status": status,
                **fields,
                "source_kind": "hook",
                "explicit": False,
                "base_seq": seq,
            },
        )
        rid = f"r{seq}"
        api.change_request(H, S, create(rid))
        assert status_label(api.state(H, S), 0, 60) == f"{label}, 1"
        api.change_request(H, S, change("withdraw", 1, rid))
        state = api.state(H, S)
        assert state["status"] == written
        if seq == 3:
            assert status_label(state, 0, 60) == "ready:asked"


DONE: StatusRequest = {
    "status": "done",
    "explicit": True,
    "source_kind": "user",
    "base_seq": 0,
}


def test_done_requires_resolution_or_withdrawal(server: Server) -> None:
    api = server.api("laptop")
    question = api.change_request(H, S, create())
    action = api.change_request(H, S, create("a", "action"))
    ack = api.change_request(H, S, change("acknowledge", 1, "a"))
    with pytest.raises(ApiError, match="409 outstanding_requests"):
        api.add_status(H, S, DONE)
    assert "status" not in api.state(H, S)
    assert list(api.requests(H, S, "history")) == [question, action, ack]
    api.change_request(H, S, change("withdraw", 1))
    with pytest.raises(ApiError, match="409 outstanding_requests"):
        api.add_status(H, S, {**DONE, "explicit": False, "source_kind": "hook"})
    assert list(api.requests(H, S)) == [ack]
    api.change_request(H, S, change("resolve", 2, "a", text="Device detected"))
    assert api.add_status(H, S, DONE)["seq"] == 1
    assert list(api.requests(H, S, "pending")) == [ack]
    with pytest.raises(ApiError, match="409 session_done"):
        api.change_request(H, S, create("new"))
    with pytest.raises(ApiError, match="409 stale_request"):
        api.change_request(H, S, change("respond", 1, text="late"))
    api.add_status(
        H,
        S,
        {
            "status": "ready",
            "reason": "idle",
            "explicit": True,
            "source_kind": "user",
            "base_seq": 1,
        },
    )
    assert "requests" not in api.state(H, S)
    api.change_request(H, S, create("new"))
    assert len(list(api.requests(H, S))) == 1


def test_failed_response_write_leaves_request_open(server: Server) -> None:
    api = server.api("laptop")
    opened = api.change_request(H, S, create())
    db = server.store._db
    db.execute("""
        CREATE TRIGGER fail_reply BEFORE INSERT ON request_events
        WHEN NEW.delivery = 'pending'
        BEGIN SELECT RAISE(ABORT, 'cannot store reply'); END
    """)
    reply = change("respond", 1, text="B")
    with pytest.raises(sqlite3.IntegrityError, match="cannot store reply"):
        api.change_request(H, S, reply)
    assert list(api.requests(H, S)) == [opened]
    assert not list(api.requests(H, S, "pending"))
    db.execute("DROP TRIGGER fail_reply")
    assert api.change_request(H, S, reply)["revision"] == 2


def test_event_ids_are_local_to_a_session(server: Server) -> None:
    api = server.api("laptop")
    api.change_request(H, S, create(priority="urgent"))
    for harness, sid in [(H, "second"), ("other", S)]:
        api.add_metadata(harness, sid, WS, {})
        assert not list(api.requests(harness, sid))
        api.change_request(harness, sid, create())
        api.change_request(harness, sid, change("withdraw", 1))
    assert api.state(H, S)["requests"]["urgent"] == 1


def test_done_and_creation_are_serialized(server: Server) -> None:
    marker, sender = server.api("laptop"), server.api("laptop")
    barrier = threading.Barrier(2)

    def attempt(mark: bool) -> str:
        barrier.wait(timeout=5)
        try:
            if mark:
                marker.add_status(H, S, DONE)
            else:
                sender.change_request(H, S, create())
        except ApiError as exc:
            return exc.code
        return "ok"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, [True, False]))
    state = marker.state(H, S)
    if results[0] == "ok":
        assert results[1] == "session_done"
        assert state["status"]["status"] == "done" and "requests" not in state
    else:
        assert results == ["outstanding_requests", "ok"]
        assert "status" not in state and state["requests"]["outstanding"] == 1
