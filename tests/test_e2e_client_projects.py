# vim: filetype=python
"""Projects on the client: `hyperspace project`, `adopt` and `root`, the
`root` alias, `ls --open --tree`, `show`, the `done` message, `launch
--project/--sibling`, the project of a direct launch, and an older server."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from _hs import FakeClaude, Server, context, make_server, prompt, text_reply
from hyperspace_client import cli as cli_mod
from hyperspace_client import projects
from hyperspace_client.api import Api
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode
from hyperspace_client.sync import Context, Syncer
from hyperspace_protocol import (
    CAP_CHILD_SESSIONS,
    CAP_LAUNCH,
    CAP_PROJECTS,
    CAP_SESSION_ORIGIN,
    CAP_SESSION_STATUS,
)

HARNESS = "claude-code"
WS = "/home/user/project"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(tmp_path / "server")
    yield s
    s.close()


@pytest.fixture
def fake(tmp_path: Path) -> FakeClaude:
    return FakeClaude(tmp_path / "claude")


@pytest.fixture
def ctx(server: Server, fake: FakeClaude, tmp_path: Path) -> Iterator[Context]:
    c = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    yield c
    c.state.close()


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: Server) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("HYPERSPACE_URL", "http://127.0.0.1")
    monkeypatch.setenv("HYPERSPACE_TOKEN", "token")
    monkeypatch.setenv("HYPERSPACE_HOST", "laptop")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(cli_mod, "Api", lambda *args, **kwargs: server.api("laptop"))
    monkeypatch.setattr(
        cli_mod,
        "_context",
        lambda cfg, state: Context(
            api=server.api("laptop"), state=state, adapter=ClaudeCode(), host=cfg.host
        ),
    )


def session(ctx: Context, fake: FakeClaude, title: str, **links: str) -> str:
    path = fake.transcript(WS)
    fake.write(path, prompt(title), text_reply())
    found = ctx.adapter.session_for_transcript(path)
    assert found is not None
    record = ctx.state.session(HARNESS, found.session_id)
    record.metadata["title"] = title
    if links:
        record.metadata["links"] = links
    ctx.state.save_session(record, ("metadata",))
    Syncer(ctx, found, WS).run()
    return found.session_id


def mark(ctx: Context, sid: str, status: str) -> None:
    seq = ctx.api.state(HARNESS, sid).get("status", {}).get("seq", 0)
    body: dict[str, Any] = {
        "status": status,
        "source_kind": "user",
        "explicit": True,
        "base_seq": seq,
    }
    if status == "ready":
        body["reason"] = "idle"
    ctx.api.add_status(HARNESS, sid, body)  # type: ignore[arg-type]


def shown(ctx: Context, sid: str) -> str | None:
    ref = ctx.api.state(HARNESS, sid).get("shown_under")
    return None if ref is None else ref["session_id"]


@pytest.mark.usefixtures("cli_env")
def test_project_moves_and_shows(
    ctx: Context,
    fake: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p = session(ctx, fake, "the project")
    q = session(ctx, fake, "the other project")
    s = session(ctx, fake, "a task", origin=p)
    assert cli_mod.main(["project", "--session", s]) == 0
    out = capsys.readouterr().out
    assert f"project   {p} [origin]" in out
    assert "shown     under the project" in out
    assert f"path      the project ({p[:8]})" in out
    # A prefix of an open session names it.
    assert cli_mod.main(["project", q[:8], "--session", s, "--note", "moved"]) == 0
    assert capsys.readouterr().out == (
        f"{s}: project {q}; shows under the other project\n"
    )
    assert shown(ctx, s) == q
    event = ctx.api.state(HARNESS, s)["project"]["event"]  # type: ignore[typeddict-item]
    assert event["note"] == "moved" and event["source"]["kind"] == "user"
    # A move that makes a cycle fails.
    assert cli_mod.main(["project", s, "--session", q]) == 1
    assert "not moved" in capsys.readouterr().err
    assert cli_mod.main(["project", "--session", q]) == 0
    out = capsys.readouterr().out
    assert f"under it  1 open sessions:\n  {s}" in out
    # In a session, the agent moves; the source names the session.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", p)
    assert cli_mod.main(["adopt", s]) == 0
    assert capsys.readouterr().out == f"{s}: project {p}; shows under the project\n"
    event = ctx.api.state(HARNESS, s)["project"]["event"]  # type: ignore[typeddict-item]
    assert event["source"] == {"kind": "agent", "host": "laptop", "session_id": p}
    assert cli_mod.main(["project", "root"]) == 0
    assert f"{p}: project root (the root session); shows under the top level" in (
        capsys.readouterr().out
    )


@pytest.mark.usefixtures("cli_env")
def test_root_and_the_alias(
    ctx: Context,
    fake: FakeClaude,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r1 = session(ctx, fake, "first root")
    r2 = session(ctx, fake, "second root")
    a = session(ctx, fake, "a task")
    assert cli_mod.main(["root"]) == 0
    assert capsys.readouterr().out == "no root session\n"
    assert cli_mod.main(["show", "root"]) == 1
    assert "no root session" in capsys.readouterr().err
    assert cli_mod.main(["root", r1]) == 0
    assert capsys.readouterr().out.startswith(
        f"{r1}  first root\nset by user on laptop"
    )
    assert shown(ctx, a) == r1
    assert cli_mod.main(["show", "root"]) == 0
    out = capsys.readouterr().out
    assert (
        f"session   {r1}" in out and "project   none: this is the root session" in out
    )
    assert f"sessions under it:\n  {a}" in out
    assert cli_mod.main(["tail", "root"]) == 0
    assert "first root" in capsys.readouterr().out
    # The hand-off: the old root shows under the new root.
    assert cli_mod.main(["root", r2]) == 0
    capsys.readouterr()
    assert shown(ctx, r1) == r2 and shown(ctx, a) == r2
    # A move of the root session fails.
    assert cli_mod.main(["project", a, "--session", r2]) == 1
    assert "the root session has no project" in capsys.readouterr().err


@pytest.mark.usefixtures("cli_env")
def test_ls_open_tree(
    ctx: Context,
    fake: FakeClaude,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = session(ctx, fake, "root work")
    p = session(ctx, fake, "a project")
    q = session(ctx, fake, "a done step", origin=p)
    s = session(ctx, fake, "a task", origin=q)
    alone = session(ctx, fake, "alone")
    assert cli_mod.main(["root", root]) == 0
    mark(ctx, q, "done")
    mark(ctx, root, "done")
    capsys.readouterr()
    assert cli_mod.main(["ls", "--tree"]) == 2
    assert cli_mod.main(["ls", "--open", "--tree"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("SESSION")
    # The done root row is first; the rest have no indent, and s shows
    # under p with a tag for the done session between them.
    assert lines[1].startswith(root) and "[root] root work" in lines[1]
    rows = {line.split()[0]: line for line in lines[2:]}
    assert set(rows) == {p, s, alone}
    order = [line.lstrip().split()[0] for line in lines[1:]]
    assert order.index(s) == order.index(p) + 1
    assert next(line for line in lines if s in line).startswith(f"  {s}")
    assert "via a done step" in rows[s]
    assert cli_mod.main(["ls", "--open", "--tree", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["session_id"] == root
    by_id = {x["session_id"]: x for x in listed}
    assert by_id[s]["state"]["shown_under"]["session_id"] == p


@pytest.mark.usefixtures("cli_env")
def test_done_says_where_the_sessions_go(
    ctx: Context,
    fake: FakeClaude,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p = session(ctx, fake, "the project")
    q = session(ctx, fake, "a sub-project", origin=p)
    session(ctx, fake, "a task", origin=q)
    session(ctx, fake, "another task", origin=q)
    alone = session(ctx, fake, "alone")
    assert cli_mod.main(["done", q, "--note", "finished"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "2 open sessions now show under the project"
    assert cli_mod.main(["done", alone]) == 0
    assert "now show" not in capsys.readouterr().out


@pytest.mark.usefixtures("cli_env")
def test_show_prints_the_project(
    ctx: Context,
    fake: FakeClaude,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p = session(ctx, fake, "the project")
    q = session(ctx, fake, "a done step", origin=p)
    s = session(ctx, fake, "a task", origin=q)
    mark(ctx, q, "done")
    assert cli_mod.main(["show", s]) == 0
    out = capsys.readouterr().out
    assert f"project   {q} [origin]\nshown     under the project\n" in out
    assert f"via       a done step ({q})" in out
    assert cli_mod.main(["show", p]) == 0
    out = capsys.readouterr().out
    assert f"sessions under it:\n  {s}" in out
    assert f"started sessions:\n  {q}" in out


def mock_api(
    capabilities: list[str],
    bodies: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    scopes: tuple[str, ...] = ("launch",),
) -> Api:
    """A server that records each launch request."""

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/whoami":
            return httpx.Response(
                200, json={"capabilities": capabilities, "scopes": list(scopes)}
            )
        if request.url.path.endswith("/state"):
            return httpx.Response(200, json=state or {})
        if request.method == "POST":
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"launch": "l_1", "verdict": "starting"})
        return httpx.Response(
            200,
            json={
                "launch": "l_1",
                "harness": HARNESS,
                "host": "agent-1",
                "state": "pending",
                "caller": "laptop",
                "created": "2026-12-12T00:00:00Z",
                "updated": "2026-12-12T00:00:00Z",
            },
        )

    client = httpx.Client(
        transport=httpx.MockTransport(route), base_url="http://server/v1"
    )
    return Api("http://server", "token", client=client)


BASE = [CAP_LAUNCH, CAP_CHILD_SESSIONS, CAP_SESSION_ORIGIN, CAP_SESSION_STATUS]


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize(
    ("argv", "stored", "sent"),
    [
        (["--project", "root"], None, "root"),
        (["--sibling"], {"project": "pp", "rule": "event", "seq": 1}, "pp"),
        (
            ["--sibling"],
            {"project": "x", "rule": "default", "seq": 0, "root": True},
            "root",
        ),
        ([], None, None),
    ],
)
def test_launch_sends_the_project(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    stored: dict[str, Any] | None,
    sent: str | None,
) -> None:
    bodies: list[dict[str, Any]] = []
    caller = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller)
    api = mock_api([*BASE, CAP_PROJECTS], bodies, {"project": stored} if stored else {})
    monkeypatch.setattr(
        cli_mod,
        "_context",
        lambda cfg, state: Context(
            api=api, state=state, adapter=ClaudeCode(), host=cfg.host
        ),
    )
    assert cli_mod.main(["launch", "--host", "agent-1", *argv, "follow up"]) == 0
    [body] = bodies
    assert body.get("project") == sent
    assert body["origin"] == caller


@pytest.mark.usefixtures("cli_env")
def test_an_older_server(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bodies: list[dict[str, Any]] = []
    scopes = ("launch", "append", "read")
    monkeypatch.setattr(
        cli_mod, "Api", lambda *args, **kwargs: mock_api(BASE, bodies, scopes=scopes)
    )
    monkeypatch.setattr(
        cli_mod,
        "_context",
        lambda cfg, state: Context(
            api=mock_api(BASE, bodies, scopes=scopes),
            state=state,
            adapter=ClaudeCode(),
            host=cfg.host,
        ),
    )
    for argv in (
        ["project", "--session", "s1"],
        ["adopt", "s1"],
        ["root"],
        ["ls", "--open", "--tree"],
    ):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", str(uuid.uuid4()))
        assert cli_mod.main(argv) == 1
        assert "capability projects" in capsys.readouterr().err
    assert cli_mod.main(["launch", "--host", "agent-1", "--project", "root", "x"]) == 0
    assert "the new session gets the default project" in capsys.readouterr().err
    [body] = bodies
    assert "project" not in body


def test_the_sync_writes_the_project_of_a_direct_launch(
    ctx: Context, fake: FakeClaude
) -> None:
    p = session(ctx, fake, "the project")
    path = fake.transcript(WS)
    fake.write(path, prompt("new"), text_reply())
    found = ctx.adapter.session_for_transcript(path)
    assert found is not None
    projects.save_project(ctx.state, HARNESS, found.session_id, p, "agent", "caller")
    Syncer(ctx, found, WS).run()
    body = ctx.api.state(HARNESS, found.session_id)
    assert body["project"]["rule"] == "event"  # type: ignore[typeddict-item]
    assert body["project"]["event"]["source"]["session_id"] == "caller"  # type: ignore[typeddict-item]
    assert ctx.state.get(f"launch_project:{HARNESS}:{found.session_id}") is None
