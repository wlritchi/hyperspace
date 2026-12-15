# vim: filetype=python
"""Follow-up sessions on the client: the CLI sends the origin of a launch,
the lists of open work show a session with an origin, and `hyperspace show`
prints the origin and the sessions that a session started."""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from _hs import FakeClaude, Server, context, make_server, prompt, text_reply
from hyperspace_client import cli as cli_mod
from hyperspace_client.api import Api
from hyperspace_client.attach import Row
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode
from hyperspace_client.sync import Context, Syncer
from hyperspace_protocol import (
    CAP_CHILD_SESSIONS,
    CAP_LAUNCH,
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
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("HYPERSPACE_URL", "http://127.0.0.1")
    monkeypatch.setenv("HYPERSPACE_TOKEN", "token")
    monkeypatch.setenv("HYPERSPACE_HOST", "laptop")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def session(ctx: Context, fake: FakeClaude, title: str, **links: str) -> str:
    """A session on the server, with `links` in its local metadata."""
    path = fake.transcript(WS)
    fake.write(path, prompt(title), text_reply())
    found = ctx.adapter.session_for_transcript(path)
    assert found is not None
    if links:
        record = ctx.state.session(HARNESS, found.session_id)
        record.metadata["links"] = links
        ctx.state.save_session(record, ("metadata",))
    Syncer(ctx, found, WS).run()
    return found.session_id


def use_server(monkeypatch: pytest.MonkeyPatch, server: Server) -> None:
    # Each command closes its client.
    monkeypatch.setattr(cli_mod, "Api", lambda *args, **kwargs: server.api("laptop"))
    monkeypatch.setattr(
        cli_mod,
        "_context",
        lambda cfg, state: Context(
            api=server.api("laptop"), state=state, adapter=ClaudeCode(), host=cfg.host
        ),
    )


@pytest.mark.usefixtures("cli_env")
def test_open_lists_show_follow_ups_and_hide_children(
    server: Server,
    ctx: Context,
    fake: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    origin = session(ctx, fake, "origin")
    followup = session(ctx, fake, "follow-up", origin=origin)
    child = session(ctx, fake, "child", parent=origin)
    use_server(monkeypatch, server)
    assert cli_mod.main(["ls", "--open", "--json"]) == 0
    listed = {s["session_id"] for s in json.loads(capsys.readouterr().out)}
    assert listed == {origin, followup}
    assert cli_mod.main(["ls", "--open", "--all", "--json"]) == 0
    listed = {s["session_id"] for s in json.loads(capsys.readouterr().out)}
    assert listed == {origin, followup, child}
    # With no terminal, `attach` prints the sessions of its list.
    assert cli_mod.main(["attach"]) == 2
    out = capsys.readouterr().out
    assert origin in out and followup in out and child not in out
    assert cli_mod.main(["attach", "--all"]) == 2
    assert child in capsys.readouterr().out


@pytest.mark.usefixtures("cli_env")
def test_the_attach_list_has_the_recently_done_sessions(
    server: Server,
    ctx: Context,
    fake: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    origin = session(ctx, fake, "origin")
    done = [session(ctx, fake, f"done {i}") for i in range(3)]
    child = session(ctx, fake, "done child", parent=origin)
    for sid in [*done, child]:
        ctx.api.add_status(
            HARNESS,
            sid,
            {"status": "done", "source_kind": "user", "explicit": True, "base_seq": 0},
        )
    use_server(monkeypatch, server)
    loaded: list[list[str]] = []

    class Picker:
        def __init__(self, load: Callable[[], list[Row]], *_: Any, **__: Any) -> None:
            self.load = load

        def run(self) -> int:
            loaded.append([r.session_id for r in self.load()])
            return 0

    monkeypatch.setattr(cli_mod.attach, "Picker", Picker)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli_mod.main(["attach"]) == 0
    assert loaded[-1][0] == origin and set(loaded[-1][1:]) == set(done)
    assert cli_mod.main(["attach", "--all"]) == 0
    assert set(loaded[-1]) == {origin, *done, child}
    config = tmp_path / "none.toml"
    config.write_text("[attach]\nrecent_done = 2\n")
    assert cli_mod.main(["attach"]) == 0
    assert loaded[-1][0] == origin and len(loaded[-1]) == 3
    config.write_text("[attach]\nrecent_done = 0\n")
    assert cli_mod.main(["attach"]) == 0
    assert loaded[-1] == [origin]
    # With no terminal, `attach` prints only the open sessions.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert cli_mod.main(["attach"]) == 2
    out = capsys.readouterr().out
    assert origin in out and not any(sid in out for sid in done)


@pytest.mark.usefixtures("cli_env")
def test_attach_takes_a_done_session(
    server: Server,
    ctx: Context,
    fake: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A prefix names an open or a recently done session. A full id names
    any session, because remote attach gives the full id of a done
    session."""
    done = [session(ctx, fake, f"done {i}") for i in range(3)]
    for sid in done:
        ctx.api.add_status(
            HARNESS,
            sid,
            {"status": "done", "source_kind": "user", "explicit": True, "base_seq": 0},
        )
    newest = ctx.api.sessions(status="done", limit="1")[0]["session_id"]
    older = next(sid for sid in done if sid != newest)
    # With recent_done = 1, only the newest done session is in the list.
    (tmp_path / "none.toml").write_text("[attach]\nrecent_done = 1\n")
    use_server(monkeypatch, server)
    attached: list[Row] = []

    def do(self: object, row: Row, action: object = None) -> None:
        attached.append(row)

    monkeypatch.setattr(cli_mod.attach.Actions, "message", lambda self, row: None)
    monkeypatch.setattr(cli_mod.attach.Actions, "do", do)
    assert cli_mod.main(["attach", older]) == 0
    assert attached[-1].session_id == older
    status = attached[-1].summary["state"].get("status")
    assert status is not None and status["status"] == "done"
    assert cli_mod.main(["attach", newest[:8]]) == 0
    assert attached[-1].session_id == newest
    # A prefix matches only the open and the recently done sessions.
    assert cli_mod.main(["attach", older[:8]]) == 1
    assert "no open or recently done session matches" in capsys.readouterr().err
    assert cli_mod.main(["attach", str(uuid.uuid4())]) == 1
    assert len(attached) == 2


@pytest.mark.usefixtures("cli_env")
def test_show_prints_the_origin_and_the_started_sessions(
    server: Server,
    ctx: Context,
    fake: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    origin = session(ctx, fake, "origin")
    followup = session(ctx, fake, "follow-up", origin=origin)
    child = session(ctx, fake, "child", parent=origin)
    ctx.api.add_status(
        HARNESS,
        followup,
        {"status": "working", "source_kind": "user", "explicit": True, "base_seq": 0},
    )
    use_server(monkeypatch, server)
    assert cli_mod.main(["show", origin]) == 0
    out = capsys.readouterr().out
    started = out.split("started sessions:\n")[1].splitlines()
    assert len(started) == 1
    assert started[0].startswith(f"  {followup}  working  ")
    assert f"child sessions:\n  {child}" in out
    assert cli_mod.main(["show", followup]) == 0
    out = capsys.readouterr().out
    assert f"origin    {origin}\n" in out
    assert "parent " not in out and "started sessions:" not in out


def mock_launch_api(capabilities: list[str], bodies: list[dict[str, Any]]) -> Api:
    """A server that records each launch request."""

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/whoami":
            return httpx.Response(
                200, json={"capabilities": capabilities, "scopes": ["launch"]}
            )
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
                "created": "2026-11-30T00:00:00Z",
                "updated": "2026-11-30T00:00:00Z",
            },
        )

    client = httpx.Client(
        transport=httpx.MockTransport(route), base_url="http://server/v1"
    )
    return Api("http://server", "token", client=client)


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize(
    ("capabilities", "link"),
    [
        ([CAP_LAUNCH, CAP_CHILD_SESSIONS, CAP_SESSION_ORIGIN], "origin"),
        # A server without `session-origin` would drop `origin`.
        ([CAP_LAUNCH, CAP_CHILD_SESSIONS], "parent"),
    ],
)
def test_launch_sends_the_origin_to_a_server_that_has_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    capabilities: list[str],
    link: str,
) -> None:
    bodies: list[dict[str, Any]] = []
    caller = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller)
    monkeypatch.setattr(
        cli_mod,
        "_context",
        lambda cfg, state: Context(
            api=mock_launch_api([*capabilities, CAP_SESSION_STATUS], bodies),
            state=state,
            adapter=ClaudeCode(),
            host=cfg.host,
        ),
    )
    assert cli_mod.main(["launch", "--host", "agent-1", "follow up"]) == 0
    assert capsys.readouterr().out == "l_1\n"
    [body] = bodies
    assert body[link] == caller
    assert {"parent", "origin"} & body.keys() == {link}
