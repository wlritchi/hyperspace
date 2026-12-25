# vim: filetype=python
"""The Codex driver against an in-process server and a fake daemon: launch,
wake, attach and `attach --new` (see "Driver" in "The Codex plugin" of the
harness plugins spec). The tests run `fake_codex.py` and
`fake_codex_daemon.py`, never the real Codex, and stop each daemon that
they start."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _hs import Server, make_server
from codex_rollouts import (
    FORK,
    ROOT,
    fork_meta,
    index,
    index_rows,
    meta,
    name,
    turn,
    write,
)
from hyperspace_client import attach, registry
from hyperspace_client.config import Config, harness_context
from hyperspace_client.drivers import Ticker
from hyperspace_client.harness_api import (
    SURRENDERED,
    DriverOptions,
    Live,
    Restorer,
    locks_unavailable,
    require,
)
from hyperspace_client.launch_common import RESUME_WAKE
from hyperspace_client.notices import refresh_states
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_client.teleport import TeleportError, fork, restore, send
from hyperspace_harness_codex import HARNESS, rollout, rpc
from hyperspace_harness_codex.driver import (
    LOCK_DIR,
    CodexDriver,
    DriverPart,
    check_args,
    uuid7_time,
)
from hyperspace_harness_codex.files import CodexFiles

FAKE_CODEX = Path(__file__).resolve().parent / "fake_codex.py"

pytestmark = pytest.mark.skipif(
    locks_unavailable() is not None, reason="cannot read locks"
)


@dataclass
class Host:
    cfg: Config
    ctx: Context
    files: CodexFiles
    driver: CodexDriver
    home: Path
    workspace: str

    @property
    def ticker(self) -> Ticker:
        return Ticker(self.driver)

    @property
    def restorer(self) -> Restorer:
        return self.driver.restorer

    def calls(self) -> list[dict[str, Any]]:
        path = self.home / "fake-daemon-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def requests(self, method: str) -> list[dict[str, Any]]:
        return [c["params"] for c in self.calls() if c.get("method") == method]

    def daemon(self, *args: str, env: dict[str, str] | None = None) -> None:
        subprocess.run(
            [str(FAKE_CODEX), "app-server", "daemon", *args],
            check=True,
            capture_output=True,
            env={
                **{k: v for k, v in os.environ.items() if k != "FAKE_CODEX_FAIL"},
                **(env or {}),
                "CODEX_HOME": str(self.home),
            },
        )

    def unload(self, sid: str) -> None:
        """The daemon unloads the thread, as after the delay of X-12."""
        with rpc.connect(self.home) as client:
            client.request("fake/unload", {"threadId": sid})

    def sync(self, sid: str) -> None:
        [session] = [s for s in self.files.discover() if s.session_id == sid]
        assert Syncer(self.ctx, session, self.workspace).run().errors == []


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(
        tmp_path / "server",
        hosts={
            "laptop": ("laptop", {"append", "read", "grant", "launch"}, "all"),
            "agent": ("agent-1", {"append", "read", "grant"}, "all"),
            "sender": ("sender", {"wake"}, "own"),
        },
    )
    yield s
    s.close()


@pytest.fixture(autouse=True)
def codex_registered() -> Iterator[None]:
    registry.use(None)
    found = {h.name: h for h in registry.harnesses()}
    registry.use({**found, "codex": HARNESS})
    yield
    registry.use(None)


def make_host(server: Server, root: Path, name: str, host: str) -> Host:
    home = root / "codex-home"
    workspace = root / "ws"
    workspace.mkdir(parents=True)
    cfg = Config(
        host=host,
        state_dir=root / "state",
        environ={
            "HYPERSPACE_CODEX_HOME": str(home),
            "HYPERSPACE_CODEX_BIN": str(FAKE_CODEX),
        },
    )
    hctx = harness_context(cfg, HARNESS)
    files = require(HARNESS, "files", HARNESS.files)(hctx)
    assert isinstance(files, CodexFiles)
    ctx = Context(
        api=server.api(name),
        state=State(cfg.state_dir),
        adapter=files,
        host=host,
    )
    register_host(ctx, force=True)
    part = require(HARNESS, "driver", HARNESS.driver)(hctx)
    options = DriverOptions(workspace=str(workspace), launches=True, max_sessions=4)
    driver = part.make(ctx, options)
    assert isinstance(driver, CodexDriver)
    return Host(cfg, ctx, files, driver, home, str(workspace))


@pytest.fixture
def laptop(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Host]:
    monkeypatch.setenv("FAKE_CODEX_PYTHON", sys.executable)
    # The home of the user's environment: attach runs the TUI with it.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    h = make_host(server, tmp_path, "laptop", "laptop")
    yield h
    h.daemon("stop")
    h.ctx.state.close()


@pytest.fixture
def agent(server: Server, tmp_path: Path, laptop: Host) -> Iterator[Host]:
    """A second host, with its own Codex home and daemon."""
    h = make_host(server, tmp_path / "agent", "agent", "agent-1")
    yield h
    h.daemon("stop")
    h.ctx.state.close()


def launched(h: Host, prompt: str = "hello", **fields: str) -> str:
    """A thread that a launch started. Return its id."""
    request = {"host": h.ctx.host, "prompt": prompt, "workspace": h.workspace}
    lid = h.ctx.api.launch("codex", {**request, **fields})["launch"]
    assert h.ticker.launch_pending() is False
    item = h.ctx.api.get_launch("codex", lid)
    assert item["state"] == "started", item
    return item["session"]


def test_a_launch_starts_a_thread_in_the_daemon(laptop: Host) -> None:
    sid = launched(laptop, model="gpt-5.5", effort="high", name="Bug hunt")
    [start] = laptop.requests("thread/start")
    assert start == {
        "cwd": laptop.workspace,
        "model": "gpt-5.5",
        "config": {"model_reasoning_effort": "high"},
    }
    assert laptop.requests("thread/name/set") == [{"threadId": sid, "name": "Bug hunt"}]
    [turn] = laptop.requests("turn/start")
    assert turn == {"threadId": sid, "input": [{"type": "text", "text": "hello"}]}
    # The driver does not set the originator of the daemon's threads.
    assert {c["client"] for c in laptop.calls()} == {"codex_app_server_daemon"}
    live = laptop.driver.live()[sid]
    assert (live.pid, live.kind) == (laptop.driver.daemon_pid(), "running")
    assert laptop.driver.processes() == 1
    links = laptop.ctx.state.session("codex", sid).metadata["links"]
    assert links["launch"]


def test_a_failed_daemon_start_fails_the_launch(
    laptop: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_FAIL", "app-server")
    lid = laptop.ctx.api.launch(
        "codex", {"host": "laptop", "prompt": "hi", "workspace": laptop.workspace}
    )["launch"]
    laptop.ticker.launch_pending()
    item = laptop.ctx.api.get_launch("codex", lid)
    assert item["state"] == "failed"
    assert "fake failure" in item["reason"]
    # A missing program did not run, so it does not count toward the cap.
    laptop.driver.bin = str(laptop.home / "no-codex")
    started = laptop.driver.launch(
        {"host": "laptop", "prompt": "hi"}, laptop.workspace, None
    )
    assert started.session is None and not started.ran


def test_a_wake_resumes_the_thread(laptop: Host, server: Server) -> None:
    sid = launched(laptop)
    laptop.sync(sid)
    laptop.unload(sid)
    ticker = laptop.ticker
    assert ticker.tick() == []
    sender = server.api("sender")
    assert sender.wake("codex", {"session": sid})["verdict"] == "waking"
    ticker.tick()
    assert laptop.requests("thread/resume")[-1] == {
        "threadId": sid,
        "cwd": laptop.workspace,
        "excludeTurns": True,
    }
    assert laptop.requests("turn/start")[-1]["input"][0]["text"] == RESUME_WAKE
    assert sid in laptop.driver.live()
    assert ticker.tick() == [sid]


def test_a_resume_needs_a_rollout_and_no_live_process(laptop: Host) -> None:
    sid = launched(laptop)
    # A loaded thread does not resume again.
    assert laptop.driver.resume(sid, "again") is False
    assert laptop.driver.resume("019b2a10-0000-7000-8000-00000000000f", "x") is False
    assert laptop.requests("thread/resume") == []


def test_the_resume_limit(laptop: Host) -> None:
    sid = launched(laptop)
    for _ in range(5):
        laptop.unload(sid)
        assert laptop.driver.resume(sid, "go") is True
    laptop.unload(sid)
    assert laptop.driver.resume(sid, "go") is False


def rows(h: Host, drivers: dict[str, Any]) -> dict[str, attach.Row]:
    found = attach.load_rows(
        h.ctx.state,
        drivers,
        "laptop",
        lambda: list(h.ctx.api.all_sessions(None, open="1")),
    )
    return {r.session_id: r for r in found}


def test_attach_to_a_loaded_and_an_unloaded_thread(laptop: Host) -> None:
    sid = launched(laptop)
    laptop.sync(sid)
    ran: list[tuple[list[str], str]] = []

    def run(argv: list[str], cwd: str) -> int:
        ran.append((argv, cwd))
        return 0

    drivers = {"codex": laptop.driver}
    actions = attach.Actions(laptop.ctx, drivers, "/", run=run, say=lambda _: None)
    loaded = rows(laptop, drivers)[sid]
    assert (loaded.action, loaded.local_label()) == (attach.ATTACH, "loaded")
    assert actions.do(loaded) is None
    command = [str(FAKE_CODEX), "resume", "-C", laptop.workspace, sid]
    assert ran[-1] == (command, laptop.workspace)
    # An unloaded thread: the TUI of the attach loads it.
    laptop.unload(sid)
    unloaded = rows(laptop, drivers)[sid]
    assert (unloaded.action, unloaded.local_label()) == (attach.RESUME, "not loaded")
    assert actions.do(unloaded) is None
    assert ran[-1] == (command, laptop.workspace)
    assert laptop.requests("thread/resume") == []
    assert attach.harness_names()["codex"] == "Codex CLI"


def test_a_thread_of_a_different_process_is_not_attachable(
    laptop: Host, tmp_path: Path
) -> None:
    """A TUI with `--no-daemon` holds the lock itself."""
    sid = "019b2a10-0000-7000-8000-000000000009"
    locks = laptop.home / LOCK_DIR
    locks.mkdir(parents=True)
    with open(locks / f"{sid}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        live = laptop.driver.live()[sid]
        assert (live.pid, live.kind) == (os.getpid(), "terminal")


def tui(h: Host, prompt: str | None) -> Any:
    """The Codex TUI of `attach --new`: it makes a thread in the daemon, and
    sends `prompt` if it is not None."""

    def run(argv: list[str], cwd: str) -> int:
        assert argv == [str(FAKE_CODEX), "-C", h.workspace]
        with rpc.Client(rpc._Socket(rpc.socket_path(h.home)), name="codex-tui") as c:  # pyright: ignore[reportPrivateUsage]
            tid = c.thread_start({"cwd": cwd})["thread"]["id"]
            if prompt is not None:
                c.turn_start(tid, prompt)
        return 0

    return run


def project_session(h: Host) -> str:
    """A thread on the server, as the project of a new session."""
    sid = launched(h, "the project")
    h.sync(sid)
    return sid


def server_project(h: Host, sid: str) -> str | None:
    found = h.ctx.api.state("codex", sid).get("project")
    return found["project"] if found and found["rule"] == "event" else None


def test_attach_new_finds_the_thread_of_the_tui(laptop: Host) -> None:
    project = project_session(laptop)
    said: list[str] = []
    actions = attach.Actions(
        laptop.ctx,
        {"codex": laptop.driver},
        laptop.workspace,
        say=said.append,
        harnesses=("codex",),
        run=tui(laptop, "hello"),
    )
    message, sid = actions.new(list, "laptop", laptop.workspace, "codex", project)
    assert message is None and sid is not None and sid != project
    assert said[0].startswith("Starting a Codex session in")
    laptop.sync(sid)
    assert server_project(laptop, sid) == project
    assert laptop.ctx.state.items("launch_project:") == []


def test_attach_new_gives_the_project_while_attached(laptop: Host) -> None:
    """The user can stay attached for days: the new thread gets its project
    soon after its first message, not when the attach ends."""
    project = project_session(laptop)
    seen: list[str | None] = []

    def run(argv: list[str], cwd: str) -> int:
        with rpc.Client(
            rpc._Socket(rpc.socket_path(laptop.home)), name="codex-tui"
        ) as c:  # pyright: ignore[reportPrivateUsage]
            tid = c.thread_start({"cwd": cwd})["thread"]["id"]
            c.turn_start(tid, "hello")
        # The sync of the hook of the first turn.
        laptop.sync(tid)
        deadline = time.monotonic() + 10
        while server_project(laptop, tid) is None and time.monotonic() < deadline:
            time.sleep(0.02)
        seen.append(server_project(laptop, tid))
        return 0

    actions = attach.Actions(
        laptop.ctx,
        {"codex": laptop.driver},
        laptop.workspace,
        say=lambda _: None,
        harnesses=("codex",),
        run=run,
        find_interval=0.01,
    )
    message, sid = actions.new(list, "laptop", laptop.workspace, "codex", project)
    assert message is None and sid is not None
    assert seen == [project]
    assert server_project(laptop, sid) == project
    assert laptop.ctx.state.items("launch_project:") == []


def test_attach_new_with_no_message(laptop: Host) -> None:
    said: list[str] = []
    actions = attach.Actions(
        laptop.ctx,
        {"codex": laptop.driver},
        laptop.workspace,
        say=said.append,
        harnesses=("codex",),
        run=tui(laptop, None),
    )
    assert actions.new(list, "laptop", laptop.workspace, "codex") == (None, None)
    assert (
        said[-1] == "The new session got no message, so Codex keeps no thread for it."
    )


def test_attach_new_skips_a_launch_in_the_same_workspace(laptop: Host) -> None:
    driver = laptop.driver
    new = driver.start_new(laptop.workspace)
    assert new.live is not None and new.session is None and new.pid is None
    launched(laptop)
    assert driver.settle(new.live, None, True).stopped


def test_attach_new_respects_the_rules_of_the_host(laptop: Host) -> None:
    laptop.driver.launches = False
    assert laptop.driver.start_new(laptop.workspace).reason == (
        "launches are off on this host"
    )
    laptop.driver.launches = True
    laptop.driver.max_sessions = 1
    launched(laptop)
    assert laptop.driver.start_new(laptop.workspace).reason == (
        "the host is at its limit of 1 codex processes"
    )


def test_the_daemon_with_session_variables_logs_once(
    laptop: Host, caplog: pytest.LogCaptureFixture
) -> None:
    laptop.daemon("start", env={"CLAUDE_CODE_SESSION_ID": "s-1"})
    with caplog.at_level(logging.WARNING, logger="hyperspace"):
        laptop.driver.daemon()
        laptop.driver.daemon()
    [record] = [r for r in caplog.records if "variables" in r.getMessage()]
    assert "CLAUDE_CODE_SESSION_ID" in record.getMessage()


def test_the_driver_starts_the_daemon_with_no_session_variables(
    laptop: Host, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    with caplog.at_level(logging.WARNING, logger="hyperspace"):
        laptop.driver.daemon()
        laptop.driver.daemon()
    pid = laptop.driver.daemon_pid()
    assert pid is not None
    environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    assert not any(e.startswith(b"CLAUDE_CODE_SESSION_ID=") for e in environ)
    assert not [r for r in caplog.records if "variables" in r.getMessage()]


def test_the_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(
        host="h",
        state_dir=tmp_path / "state",
        environ={
            "HYPERSPACE_CODEX_HOME": str(tmp_path / "home"),
            "HYPERSPACE_CODEX_BIN": "no-such-codex",
            "HYPERSPACE_CODEX_ARGS": '["--search"]',
        },
    )
    part = require(HARNESS, "driver", HARNESS.driver)(harness_context(cfg, HARNESS))
    assert isinstance(part, DriverPart)
    assert part.config_dir == tmp_path / "home"
    assert part.args == ["--search"]
    assert part.unavailable() == "no-such-codex not on the PATH"
    part.bin = str(FAKE_CODEX)
    assert part.unavailable(tmp_path / "no-locks") == f"no {tmp_path / 'no-locks'}"
    assert part.direct_unavailable() is None


@pytest.mark.parametrize(
    "arg",
    [
        "--no-daemon",
        "-p",
        "--profile=x",
        "-c",
        "-ckey=1",
        "--config",
        "-C",
        "-C/x",
        "--cd",
        "--strict-config",
        "--dangerously-bypass-hook-trust",
        "--remote",
        "--oss",
        "resume",
        "--",
    ],
)
def test_check_args_refuses(arg: str) -> None:
    with pytest.raises(Exception, match="cannot contain"):
        check_args([arg])


def test_check_args() -> None:
    assert check_args(["--search", "-m", "gpt-5.5", "--sandbox", "workspace-write"])
    with pytest.raises(Exception, match="list of non-empty strings"):
        check_args("--search")


def test_uuid7_time() -> None:
    assert uuid7_time("019b2a10-0000-7000-8000-000000000001") == 0x019B2A100000 / 1000
    assert uuid7_time("6f1c2b0e-8d0a-4c3b-9a55-1f2e3d4c5b6a") is None
    assert uuid7_time("not a uuid") is None


def test_the_attach_command_names_a_different_home(
    laptop: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = launched(laptop)
    monkeypatch.delenv("CODEX_HOME")
    command = laptop.driver.attach_argv(sid, Live(None, True, None))
    assert command.argv == [
        "env",
        f"CODEX_HOME={laptop.home}",
        str(FAKE_CODEX),
        "resume",
        "-C",
        laptop.workspace,
        sid,
    ]


def test_settle_of_an_existing_session(laptop: Host) -> None:
    assert laptop.driver.settle(Live(None, True, "x"), "x").session == "x"
    assert laptop.driver.settle(None).session is None


# --- Restore, teleport and fork ------------------------------------------------------


def rollouts(h: Host, sid: str) -> list[Path]:
    return h.files.logs(sid)


def test_a_teleport_to_a_different_workspace_and_back(
    laptop: Host, agent: Host
) -> None:
    sid = launched(laptop)
    laptop.sync(sid)
    with pytest.raises(TeleportError, match="running"):
        send(laptop.ctx, laptop.restorer, sid, "agent-1")
    laptop.unload(sid)
    [path] = rollouts(laptop, sid)
    data = path.read_bytes()
    send(laptop.ctx, laptop.restorer, sid, "agent-1")
    # Codex does not find the rollout that went aside.
    assert rollouts(laptop, sid) == []
    assert [p.name for p in path.parent.iterdir() if SURRENDERED in p.name]

    result = restore(agent.ctx, agent.restorer, sid, agent.workspace)
    [copy] = rollouts(agent, sid)
    assert result.transcript == copy
    assert copy.relative_to(agent.home) == path.relative_to(laptop.home)
    # The thread gets the directory of the restore (X-13), and the daemon
    # writes it to the rollout.
    assert agent.requests("thread/resume")[-1]["cwd"] == agent.workspace
    assert copy.read_bytes().startswith(data) and copy.read_bytes() != data
    lease = agent.ctx.api.state("codex", sid)["lease"]
    assert (lease["state"], lease.get("host")) == ("held", "agent-1")
    # A wake of the thread on the new host runs a turn. The log of the thread
    # continues on the server.
    agent.unload(sid)
    assert agent.driver.resume(sid, "go on", agent.workspace)
    agent.sync(sid)
    assert agent.ctx.api.manifest("codex", sid)["state"]["state"] != "conflicted"

    agent.unload(sid)
    send(agent.ctx, agent.restorer, sid, "laptop")
    restore(laptop.ctx, laptop.restorer, sid, laptop.workspace)
    [back] = rollouts(laptop, sid)
    assert back == path and b"go on" in back.read_bytes()
    assert laptop.requests("thread/resume")[-1]["cwd"] == laptop.workspace


def test_a_fork_is_a_thread_with_a_new_id(laptop: Host) -> None:
    sid = launched(laptop)
    laptop.sync(sid)
    result = fork(laptop.ctx, laptop.restorer, sid, laptop.workspace)
    new = result.new_id
    [path] = rollouts(laptop, new)
    assert new in path.name and result.transcript == path
    meta = rollout.first_meta(path.read_bytes())
    assert meta is not None
    assert (meta["id"], meta["forked_from_id"]) == (new, sid)
    links = laptop.ctx.api.manifest("codex", new)["metadata"]["links"]
    assert links["forked_from"] == sid
    # The fork resumes as a thread of its own.
    laptop.unload(new)
    assert laptop.driver.resume(new, "and now")
    assert b"and now" in path.read_bytes()


def test_a_codex_fork_brings_its_base(laptop: Host, agent: Host) -> None:
    data = meta(ROOT) + turn("a", "b")
    write(laptop.home, name(ROOT), data)
    write(
        laptop.home,
        name(FORK, "2026-12-14T11-00-00"),
        fork_meta(FORK, ROOT) + turn("c", "d"),
    )
    laptop.sync(ROOT)
    laptop.sync(FORK)
    assert laptop.ctx.api.manifest("codex", FORK)["metadata"]["bases"] == [ROOT]
    # A teleport of the base is refused while the fork on this host reads it.
    with pytest.raises(TeleportError, match=f"{FORK} on this host read"):
        send(laptop.ctx, laptop.restorer, ROOT, "agent-1")
    send(laptop.ctx, laptop.restorer, FORK, "agent-1")
    with pytest.raises(TeleportError, match=f"restore of {ROOT} failed"):
        restore(agent.ctx, agent.restorer, FORK, agent.workspace)
    send(laptop.ctx, laptop.restorer, ROOT, "agent-1")
    restore(agent.ctx, agent.restorer, FORK, agent.workspace)
    [copy] = rollouts(agent, ROOT)
    assert copy.read_bytes().startswith(data)
    assert rollouts(agent, FORK)
    for sid in (ROOT, FORK):
        lease = agent.ctx.api.state("codex", sid)["lease"]
        assert (lease["state"], lease.get("host")) == ("held", "agent-1")
    # The restore records the bases at once: before its first sync, the
    # fork on this host keeps its base here.
    assert agent.ctx.state.session("codex", FORK).metadata["bases"] == [ROOT]
    agent.unload(ROOT)
    with pytest.raises(TeleportError, match=f"{FORK} on this host read"):
        send(agent.ctx, agent.restorer, ROOT, "laptop")


REVERT = "019b2a10-0000-7000-8000-0000000000a1"


def revert(h: Host, sid: str) -> Path:
    """A revert of the thread, as Codex writes it: a new rollout with only a
    `session_meta` that points into the old rollout, and the index row of
    the new rollout (X-29)."""
    later = datetime.now(UTC) + timedelta(hours=1)
    stamp = later.strftime("%Y-%m-%dT%H-%M-%S")
    base = {"thread_id": sid, "end_ordinal_exclusive": 3, "end_byte_offset": 99}
    path = write(h.home, name(sid, stamp, REVERT), meta(sid, history_base=base))
    index(h.home, [(sid, str(path), None, None)])
    return path


def test_a_teleport_back_after_a_revert_resumes_the_revert(
    laptop: Host, agent: Host
) -> None:
    """The first host still has the index row of the old rollout. Codex
    resumes the rollout of the row (X-33), so the restore changes the row."""
    sid = launched(laptop)
    laptop.sync(sid)
    laptop.unload(sid)
    [first] = rollouts(laptop, sid)
    assert index_rows(laptop.home)[sid] == (str(first), 0)
    send(laptop.ctx, laptop.restorer, sid, "agent-1")
    restore(agent.ctx, agent.restorer, sid, agent.workspace)
    agent.unload(sid)
    newest = revert(agent, sid)
    agent.sync(sid)
    send(agent.ctx, agent.restorer, sid, "laptop")

    restore(laptop.ctx, laptop.restorer, sid, laptop.workspace)
    back = laptop.home / newest.relative_to(agent.home)
    assert rollouts(laptop, sid) == [first, back]
    assert index_rows(laptop.home)[sid] == (str(back), 0)
    laptop.unload(sid)
    assert laptop.driver.resume(sid, "after the revert")
    assert b"after the revert" in back.read_bytes()
    assert b"after the revert" not in first.read_bytes()


def test_a_forced_restore_moves_an_archived_copy_aside(laptop: Host) -> None:
    first = write(laptop.home, name(ROOT), meta(ROOT) + turn("a", "b"))
    second = revert(laptop, ROOT)
    laptop.sync(ROOT)
    # An archive of Codex moves each rollout to `archived_sessions/`, with
    # no directory of the date, and archives the row (X-34).
    archived = laptop.home / "archived_sessions"
    archived.mkdir()
    moved: list[Path] = []
    for path in (first, second):
        target = archived / path.name
        path.rename(target)
        moved.append(target)
    index(laptop.home, [(ROOT, str(moved[1]), None, None)], archived=True)

    with pytest.raises(TeleportError, match="--force"):
        restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace)
    restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace, force=True)
    # Each rollout of the archived copy went aside, not only its main log.
    assert not any(p.exists() for p in moved)
    assert len([p for p in archived.rglob("*") if SURRENDERED in p.name]) == 2
    assert rollouts(laptop, ROOT) == [first, second]
    assert index_rows(laptop.home)[ROOT] == (str(second), 0)
    laptop.unload(ROOT)
    assert laptop.driver.resume(ROOT, "unarchived")
    assert b"unarchived" in second.read_bytes()


LOCAL_REVERT = "019b2a10-0000-7000-8000-0000000000a2"


def kept_after_a_revert(laptop: Host, agent: Host) -> tuple[Path, Path]:
    """The laptop keeps its copy of ROOT after a lost lease, because the
    fork FORK on the laptop reads it. The agent then reverts ROOT and
    teleports it back. Return the laptop's rollout of ROOT, and the path on
    the laptop of the rollout of the revert."""
    first = write(laptop.home, name(ROOT), meta(ROOT) + turn("a", "b"))
    write(
        laptop.home,
        name(FORK, "2026-12-14T11-00-00"),
        fork_meta(FORK, ROOT) + turn("c", "d"),
    )
    index(laptop.home, [(ROOT, str(first), None, None)])
    laptop.sync(ROOT)
    laptop.sync(FORK)
    restore(agent.ctx, agent.restorer, ROOT, agent.workspace, steal=True)
    refresh_states(laptop.ctx, laptop.restorer)
    [notice] = laptop.ctx.state.take_notices("codex", ROOT)
    assert f"read its files: {FORK}" in notice
    assert rollouts(laptop, ROOT) == [first]
    assert index_rows(laptop.home)[ROOT] == (str(first), 0)
    agent.unload(ROOT)
    newest = revert(agent, ROOT)
    agent.sync(ROOT)
    send(agent.ctx, agent.restorer, ROOT, "laptop")
    return first, laptop.home / newest.relative_to(agent.home)


def test_a_restore_keeps_an_older_copy_at_its_own_place(
    laptop: Host, agent: Host
) -> None:
    """Each local rollout is at its restore path, and the server has it. The
    restore needs no --force, and the fork keeps its base."""
    first, back = kept_after_a_revert(laptop, agent)
    data = first.read_bytes()

    restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace)
    assert rollouts(laptop, ROOT) == [first, back]
    # The restore on the agent changed the directory in the old rollout
    # (X-31), so the laptop's copy gets the rest of it.
    assert first.read_bytes().startswith(data) and first.read_bytes() != data
    assert not [p for p in first.parent.iterdir() if SURRENDERED in p.name]
    assert index_rows(laptop.home)[ROOT] == (str(back), 0)
    laptop.unload(ROOT)
    assert laptop.driver.resume(ROOT, "after the revert")
    assert b"after the revert" in back.read_bytes()


def test_a_restore_refuses_an_older_copy_that_differs(
    laptop: Host, agent: Host
) -> None:
    """The local rollout at its restore path is not a prefix of the
    backup: the restore names it, and --force moves it aside."""
    first, back = kept_after_a_revert(laptop, agent)
    with first.open("ab") as f:
        f.write(turn("not", "on the server"))

    with pytest.raises(TeleportError, match="differs from the backup"):
        restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace)
    restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace, force=True)
    assert rollouts(laptop, ROOT) == [first, back]
    assert b"on the server" not in first.read_bytes()
    [aside] = [p for p in first.parent.iterdir() if SURRENDERED in p.name]
    assert b"on the server" in aside.read_bytes()
    assert index_rows(laptop.home)[ROOT] == (str(back), 0)


def test_a_restore_refuses_a_local_rollout_that_the_server_does_not_have(
    laptop: Host, agent: Host
) -> None:
    """A local rollout that is not in the backup is a different copy: the
    restore refuses, and --force moves the whole copy aside."""
    first, back = kept_after_a_revert(laptop, agent)
    later = datetime.now(UTC) + timedelta(hours=2)
    local = write(
        laptop.home,
        name(ROOT, later.strftime("%Y-%m-%dT%H-%M-%S"), LOCAL_REVERT),
        meta(ROOT),
    )

    with pytest.raises(TeleportError, match="--force"):
        restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace)
    restore(laptop.ctx, laptop.restorer, ROOT, laptop.workspace, force=True)
    assert not local.exists()
    assert rollouts(laptop, ROOT) == [first, back]
    assert index_rows(laptop.home)[ROOT] == (str(back), 0)


def test_native_prompt_launch_and_draft_recovery(laptop: Host) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from hyperspace_client.prompt import Drafts

    project = project_session(laptop)
    drafts = Drafts(laptop.ctx.state, laptop.ctx.api.cache_identity)
    ran: list[tuple[list[str], str]] = []

    def run(argv: list[str], cwd: str) -> int:
        # A failed attach must not re-send a prompt that already started.
        assert not drafts.recent()
        ran.append((argv, cwd))
        return 1

    actions = attach.Actions(
        laptop.ctx,
        {"codex": laptop.driver},
        laptop.workspace,
        harnesses=("codex",),
        run=run,
    )

    def enter(keys: str) -> tuple[str | None, str | None]:
        with (
            create_pipe_input() as inp,
            create_app_session(input=inp, output=DummyOutput()),
        ):
            inp.send_text(keys + "\x03")
            return actions.compose(list, project=project)

    laptop.driver.launches = False
    message, sid = enter("@astra Check this\\\rand this too\r")
    assert message and "launches are off" in message and sid is None
    [saved] = drafts.recent()
    assert saved.text == "Check this\nand this too"
    assert saved.project == project and not ran

    laptop.driver.launches = True
    message, sid = enter("\x12\x0e\r\r")
    assert message and "status 1" in message and sid is not None
    assert laptop.requests("thread/start")[-1] == {
        "cwd": laptop.workspace,
        "model": "gpt-6.3-astra",
    }
    assert laptop.requests("turn/start")[-1] == {
        "threadId": sid,
        "input": [{"type": "text", "text": saved.text}],
    }
    assert ran == [
        ([str(FAKE_CODEX), "resume", "-C", laptop.workspace, sid], laptop.workspace)
    ]
    laptop.sync(sid)
    assert server_project(laptop, sid) == project
