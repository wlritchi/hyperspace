# vim: filetype=python
"""The core with the Codex plugin, against an in-process server: the sync
of plain and compressed rollouts, the hooks, the current session and the
install (see "The Codex plugin" in the harness plugins spec). The tests run
`fake_codex.py`, never the real Codex."""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import zstandard

from _hs import Server, make_server
from codex_rollouts import (
    CHILD,
    ROOT,
    WS,
    child_meta,
    index,
    meta,
    name,
    payload,
    turn,
    write,
)
from hyperspace_client import cli, hook_core, launch_common, registry
from hyperspace_client.config import Config, harness_context, load
from hyperspace_client.harness_api import require
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_harness_codex import HARNESS
from hyperspace_harness_codex.files import CodexFiles
from store import SessionKey

FAKE_CODEX = Path(__file__).resolve().parent / "fake_codex.py"


@dataclass
class Host:
    cfg: Config
    ctx: Context
    files: CodexFiles
    home: Path


@pytest.fixture(autouse=True)
def codex_registered() -> Iterator[None]:
    registry.use(None)
    found = {h.name: h for h in registry.harnesses()}
    registry.use({**found, "codex": HARNESS})
    yield
    registry.use(None)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(tmp_path / "server")
    yield s
    s.close()


@pytest.fixture
def host(server: Server, tmp_path: Path) -> Iterator[Host]:
    home = tmp_path / "codex-home"
    cfg = Config(
        host="laptop",
        state_dir=tmp_path / "state",
        environ={"HYPERSPACE_CODEX_HOME": str(home)},
    )
    files = require(HARNESS, "files", HARNESS.files)(harness_context(cfg, HARNESS))
    assert isinstance(files, CodexFiles) and files.home == home
    ctx = Context(
        api=server.api("laptop"),
        state=State(cfg.state_dir),
        adapter=files,
        host="laptop",
    )
    register_host(ctx, force=True)
    yield Host(cfg, ctx, files, home)
    ctx.state.close()


def sync(h: Host, transcript: Path) -> Any:
    session = h.files.session_for_transcript(transcript)
    assert session is not None
    return Syncer(h.ctx, session, WS).run()


def server_log(server: Server, sid: str, rel: str) -> tuple[bytes, int]:
    """The bytes of the active branch of a log, and the number of its
    generations."""
    key = SessionKey("default", "codex", sid)
    manifest = server.store.manifest(key)
    entry = next(f for f in manifest["files"] if f["path"] == rel)
    data = server.store.read_log(key, entry["active"], 0, None)
    return data, len(entry["generations"])


def test_the_sync_of_a_thread(host: Host, server: Server) -> None:
    data = meta(ROOT) + turn("fix the bug", "fixed")
    path = write(host.home, name(ROOT), data)
    index(host.home, [(ROOT, str(path), "fix the bug", "Bug hunt")])
    result = sync(host, path)
    assert result.errors == []
    rel = f"rollouts/{name(ROOT)}"
    assert server_log(server, ROOT, rel) == (data, 1)
    metadata = host.ctx.api.manifest("codex", ROOT)["metadata"]
    assert metadata["title"] == "Bug hunt"
    assert metadata["model"] == "gpt-5.5"
    assert metadata["harness_version"] == "0.177.4"
    assert metadata["workspace"] == WS
    assert (
        cli.tail(host.ctx.api, ROOT, 1, "codex", host.cfg)
        == "> user\nfix the bug\n\nfixed"
    )


def test_a_subagent_thread_links_its_parent(host: Host) -> None:
    write(host.home, name(ROOT), meta(ROOT) + turn("a", "b"))
    child = write(host.home, name(CHILD), child_meta(CHILD, ROOT) + turn("look", "ok"))
    sync(host, child)
    assert host.ctx.api.manifest("codex", CHILD)["metadata"]["links"] == {
        "parent": ROOT
    }


def test_a_compressed_rollout_continues_its_log(host: Host, server: Server) -> None:
    """Codex compresses a rollout after 7 days, and writes the plain file
    again at the next append (X-2). The log on the server continues, with
    no new branch."""
    first = meta(ROOT) + turn("one", "1")
    plain = write(host.home, name(ROOT), first)
    sync(host, plain)
    rel = f"rollouts/{name(ROOT)}"
    packed = write(host.home, name(ROOT), first, compressed=True)
    plain.unlink()
    assert sync(host, packed).diverged is False
    assert server_log(server, ROOT, rel) == (first, 1)
    more = first + turn("two", "2")
    write(host.home, name(ROOT), more)
    packed.unlink()
    assert sync(host, plain).diverged is False
    assert server_log(server, ROOT, rel) == (more, 1)


def test_an_old_thread_that_is_only_compressed(host: Host, server: Server) -> None:
    data = meta(ROOT) + turn("old", "work")
    packed = write(host.home, name(ROOT), data, compressed=True)
    sync(host, packed)
    assert server_log(server, ROOT, f"rollouts/{name(ROOT)}") == (data, 1)
    assert zstandard.ZstdDecompressor().decompress(packed.read_bytes()) == data


# --- Hooks ---------------------------------------------------------------------------


def hook(h: Host, body: dict[str, Any], started: list[list[str]]) -> str:
    """Run the hook command as Codex does, with no server URL (so no resume
    check) and no detached processes."""
    return hook_core.handle(HARNESS, body, h.cfg, start=started.append)


def test_the_hooks_give_the_brief_and_the_status(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(launch_common.OFF_ENV, "off")
    path = write(host.home, name(ROOT), meta(ROOT) + turn("a", "b"))
    started: list[list[str]] = []
    out = json.loads(
        hook(host, payload("SessionStart", path, source="startup"), started)
    )
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert f"Hyperspace tracks this session ({ROOT})" in context
    assert "do not use request_user_input" in context
    assert "alone with default permissions first" in context
    assert "allow rule can match even outside a project" in context
    assert "Only if the sandbox" in context
    assert 'retry with `sandbox_permissions: "require_escalated"`' in context
    assert "--brief-file PATH" in context
    checkpoint = ["--quiet", "sync", "--checkpoint", "--transcript", str(path)]
    assert started[0][:5] == checkpoint
    assert hook(host, payload("UserPromptSubmit", path, prompt="go"), started) == ""
    state = host.ctx.state
    assert state.wanted_status("codex", ROOT)[0]["status"] == "working"
    hook(host, payload("Stop", path), started)
    want = state.wanted_status("codex", ROOT)[0]
    assert (want["status"], want.get("reason")) == ("ready", "idle")
    # A notice reaches the agent at its next tool call.
    state.add_notice("codex", ROOT, "status", "[hyperspace] a notice")
    out = json.loads(hook(host, payload("PreToolUse", path, tool_name="exec"), started))
    assert out["hookSpecificOutput"]["additionalContext"] == "[hyperspace] a notice"
    assert hook(host, payload("PreToolUse", path, tool_name="exec"), started) == ""


def test_a_wake_prompt_does_not_reopen_a_done_thread(host: Host) -> None:
    path = write(host.home, name(ROOT), meta(ROOT) + turn("a", "b"))
    state = host.ctx.state
    state.save_session(state.session("codex", ROOT))
    state.save_status(
        "codex", ROOT, {"status": "done", "seq": 1, "explicit": True}, 1.0
    )
    hook(host, payload("UserPromptSubmit", path, prompt=launch_common.RESUME_WAKE), [])
    assert state.wanted_status("codex", ROOT) is None
    hook(host, payload("UserPromptSubmit", path, prompt="more please"), [])
    assert state.wanted_status("codex", ROOT)[0]["status"] == "working"


# --- Current session and install ------------------------------------------------------


def test_the_current_session_of_a_codex_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A daemon that a Claude Code session started gives its variables to
    the agent's commands (X-8). The Codex result is direct, so it wins."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("CODEX_THREAD_ID", ROOT)
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "call-1")
    found = registry.current(os.environ)
    assert found is not None
    assert (found[0].name, found[1].session_id) == ("codex", ROOT)
    monkeypatch.delenv("CODEX_TOOL_CALL_ID")
    found = registry.current(os.environ)
    assert found is not None and found[0].name == "claude-code"


def test_harness_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(launch_common, "installed_version", lambda: "0.31.0")
    home = tmp_path / "home"
    args = cli.build_parser().parse_args(["harness", "install", "codex"])
    cfg = load(
        env={
            "HYPERSPACE_CODEX_BIN": str(FAKE_CODEX),
            "HYPERSPACE_CODEX_HOME": str(home),
        },
        path=tmp_path / "none.toml",
    )
    cfg.state_dir = tmp_path / "state"
    assert args.func(args, cfg) == 0
    out = capsys.readouterr().out
    assert out.startswith("codex plugin: installed 0.31.0+")
    assert out.endswith("; trusted 12 hooks\n")
    installed = home / "plugins" / "cache" / "hyperspace" / "hyperspace"
    (version,) = os.listdir(installed)
    skills = installed / version / "skills"
    skill = (skills / "session-status" / "SKILL.md").read_text()
    # The skills name the question tool of each registered harness.
    assert "request_user_input in codex" in skill
    for skill_name in (
        "session-status",
        "projects",
        "session-overview",
        "followups",
        "done",
    ):
        text = " ".join((skills / skill_name / "SKILL.md").read_text().split())
        assert "alone with default permissions first" in text
        assert "Only if the sandbox blocks" in text
        assert (
            'Codex permits escalation, retry with `sandbox_permissions: "require_escalated"`'
            in text
        )
    followups = (skills / "followups" / "SKILL.md").read_text()
    example = (
        followups.split("## How to start it")[1]
        .split("`hyperspace launch ", 1)[1]
        .split("`", 1)[0]
    )
    assert shlex.split(example) == [
        "--wait",
        "--name",
        "<short task name>",
        "--workspace",
        "<repository root>",
        "--brief-file",
        "<path to brief>",
    ]
    assert "other harnesses only" in followups
    assert (
        "hyperspace done --by-user --note '<note>'"
        in (skills / "done" / "SKILL.md").read_text()
    )
