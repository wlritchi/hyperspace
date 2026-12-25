# vim: filetype=python
"""The launcher: heartbeats, idle exit, the close of `done` background jobs,
and the resumes in runner mode, against an in-process server. A fake
`claude rm` and a fake `claude --bg` record their calls; the real `claude` and
the real ~/.claude are never used."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import logging
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from _hs import FakeClaude, Server, make_server, prompt, text_reply
from hyperspace_client import harness_api, launch_common, registry
from hyperspace_client.api import Api, ApiError
from hyperspace_client.builtin.claude_code import adapter as claude_code_mod
from hyperspace_client.builtin.claude_code import launcher as launcher_mod
from hyperspace_client.builtin.claude_code.adapter import (
    ClaudeCode,
    ContinuedFrom,
    TimerChange,
    stale_timers,
    timer_change,
)
from hyperspace_client.builtin.claude_code.backfill import Runner
from hyperspace_client.builtin.claude_code.hooks import handle
from hyperspace_client.builtin.claude_code.launcher import (
    IDLE_STOP_OPEN,
    START_CHECK,
    Launcher,
    close_after_exit,
    close_job,
    launch_argv,
    launch_job_id,
    launch_session,
    load_unclosed,
    record_refusal,
    run_bg,
    run_rm,
)
from hyperspace_client.builtin.claude_code.notices import session_start_notice
from hyperspace_client.builtin.claude_code.settings import check_claude_args
from hyperspace_client.builtin.claude_code.trust import ClaudeTrust
from hyperspace_client.cli import (
    _hook_heartbeat,
    _print_status_table,
    main,
    status_label,
)
from hyperspace_client.config import Config, ConfigError, load
from hyperspace_client.drivers import Group, Ticker
from hyperspace_client.launch_common import (
    FOREIGN_LAUNCH,
    IDLE_STOP,
    LOCK_FD_ENV,
    MAX_RESUMES,
    RECHECK,
    RESTART,
    RESUME_WAITING,
    RESUME_WAKE,
    RESUME_WORKING,
    START_RETRY,
    Installation,
    RunResult,
    host_lock,
    needs_process,
    reexec,
    running_limit,
    save_launch_links,
    takeover_waits,
)
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_client.teleport import HeldRestore, TeleportError, restore
from hyperspace_protocol import Launch, LaunchRequest, SessionStateBody, SessionSummary
from store import SessionKey

WS = "/home/wlritchi/hyperspace"
HARNESS = "claude-code"
FAKE = str(Path(__file__).resolve().parent / "fake_claude.py")


class Host(ClaudeCode):
    """A Claude Code config directory whose live sessions the test sets."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.live: list[str] = []
        # Session id to (job name, end of its turn) of an idle process.
        self.idle: dict[str, tuple[str, float]] = {}
        # The job names and session ids of `claude attach` clients.
        self.clients: set[str] = set()

    def idle_since(self, session_id: str) -> tuple[str, float] | None:
        return self.idle.get(session_id)

    def attached(self, names: Collection[str]) -> bool:
        return bool(self.clients & set(names))

    def live_processes(
        self, continued_from: ContinuedFrom | None = None
    ) -> list[list[str]]:
        return [[sid] for sid in self.live]

    def is_running(self, session_id: str) -> bool:
        return session_id in self.live


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps = 0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.t += seconds


class Rm:
    """A fake `claude rm` that records each call and the server's length of
    the session's transcript at that time."""

    def __init__(self, ctx: Context, code: int = 0, output: str = "") -> None:
        self.ctx = ctx
        self.code = code
        self.output = output
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(argv)
        return self.code, self.output


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(
        tmp_path / "server",
        hosts={
            "laptop": ("laptop", {"append", "read", "grant", "launch"}, "all"),
            "agent": ("agent-1", {"append", "read", "grant"}, "granted"),
            "sender": ("sender", {"wake"}, "own"),
            "subspace": ("subspace", {"wake", "reopen"}, "own"),
            "other": ("other", {"launch"}, "own"),
        },
    )
    yield s
    s.close()


@pytest.fixture
def fake(tmp_path: Path) -> FakeClaude:
    return FakeClaude(tmp_path / "claude")


@pytest.fixture
def host(fake: FakeClaude) -> Host:
    return Host(fake.root)


@pytest.fixture
def ctx(server: Server, host: Host, tmp_path: Path) -> Iterator[Context]:
    c = Context(
        api=server.api("laptop"),
        state=State(tmp_path / "state"),
        adapter=host,
        host="laptop",
    )
    yield c
    c.state.close()


def session(ctx: Context, fake: FakeClaude, *records: dict[str, Any]) -> str:
    """A session with `records`, synced to the server. Return its id."""
    path = fake.transcript(WS)
    fake.write(path, *(records or (prompt("hi"), text_reply())))
    found = ctx.adapter.session_for_transcript(path)
    assert found is not None
    Syncer(ctx, found, WS).run()
    return found.session_id


def mark(ctx: Context, sid: str, status: str) -> None:
    current = ctx.api.state(HARNESS, sid).get("status")
    body: dict[str, Any] = {
        "status": status,
        "source_kind": "user",
        "explicit": True,
        "base_seq": current["seq"] if current else 0,
    }
    if status == "ready":
        body["reason"] = "idle"
    ctx.api.add_status(HARNESS, sid, body)  # pyright: ignore[reportArgumentType]


def job(fake: FakeClaude, short: str, sid: str, **extra: Any) -> Path:
    directory = fake.root / "jobs" / short
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "state.json"
    path.write_text(json.dumps({"sessionId": sid, **extra}))
    return path


def state(ctx: Context, sid: str) -> SessionStateBody:
    return ctx.api.state(HARNESS, sid)


def no_start(args: list[str]) -> None:
    raise AssertionError(f"the launcher started {args}")


def launcher(ctx: Context, host: Host, rm: Rm, clock: Clock, **kw: Any) -> Launcher:
    kw.setdefault("start", no_start)
    return Launcher(
        ctx,
        host,
        "claude",
        60,
        kw.pop("idle_exit", None),
        run_rm=rm,
        sleep=clock.sleep,
        clock=clock,
        **kw,
    )


def test_heartbeat_makes_session_live_then_stopped(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    clock = Clock()
    run = launcher(ctx, host, Rm(ctx), clock)
    host.live = [sid]
    run.tick()
    live = state(ctx, sid)["liveness"]
    assert (live["state"], live["host"]) == ("live", "laptop")
    host.live = []
    run.tick()
    assert state(ctx, sid)["liveness"]["state"] == "stopped"


def test_config_dirs_of_one_host_keep_their_own_liveness(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    first = session(ctx, fake)
    fake_b = FakeClaude(tmp_path / "claude-b")
    host_b = Host(fake_b.root)
    ctx_b = Context(api=ctx.api, state=ctx.state, adapter=host_b, host="laptop")
    second = session(ctx_b, fake_b)
    host.live, host_b.live = [first], [second]
    run_a = launcher(ctx, host, Rm(ctx), Clock())
    clock_b = Clock()
    run_b = launcher(ctx_b, host_b, Rm(ctx_b), clock_b, idle_exit=60.0)
    run_a.tick()
    run_b.tick()
    for sid in (first, second):
        assert state(ctx, sid)["liveness"]["state"] == "live"
    # A refusal in one config directory stays when the other one sweeps.
    record_refusal(ctx.state, host, job_for(host, fake, "aa", first), "unpushed")
    run_b.tick()
    assert set(load_unclosed(ctx.state, host)) == {"aa"}
    # The second launcher stops for idle; its last heartbeat ends only its
    # own sessions.
    host_b.live = []
    assert run_b.run(max_ticks=5) == 0
    assert state(ctx, second)["liveness"]["state"] == "stopped"
    assert state(ctx, first)["liveness"]["state"] == "live"


def test_idle_exit_sends_final_heartbeat(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    clock = Clock()
    host.live = [sid]
    run = launcher(ctx, host, Rm(ctx), clock, idle_exit=120.0)
    run.tick()
    host.live = []
    assert run.run(max_ticks=10) == 0
    assert clock.sleeps == 2
    assert state(ctx, sid)["liveness"]["state"] == "stopped"


def test_stay_never_exits(ctx: Context, host: Host) -> None:
    clock = Clock()
    run = launcher(ctx, host, Rm(ctx), clock, idle_exit=None)
    assert run.run(max_ticks=30) == 0
    assert clock.sleeps == 30


def client(version: str, **plugins: str) -> Installation:
    """An installation with the client `version` and the `plugins`, by the
    name after `hyperspace-harness-`."""
    found = {"hyperspace-client": version}
    found.update({f"hyperspace-harness-{k}": v for k, v in plugins.items()})
    return found


class Versions:
    """Give each installation in turn, then the last one at each later read."""

    def __init__(self, *found: Installation | None) -> None:
        self.found = list(found)

    def __call__(self) -> Installation | None:
        if len(self.found) > 1:
            return self.found.pop(0)
        return self.found[0]


def test_new_client_version_restarts_the_launcher(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    host.live = [session(ctx, fake)]
    clock = Clock()
    installed = Versions(client("1.0"), client("1.0"), client("1.1"))
    run = launcher(
        ctx,
        host,
        Rm(ctx),
        clock,
        idle_exit=600.0,
        at_start=client("1.0"),
        installed=installed,
    )
    # The first tick with 1.1 waits for one more tick with 1.1.
    assert run.run(max_ticks=10) == RESTART
    assert clock.sleeps == 3


def test_new_plugin_restarts_the_launcher(
    ctx: Context, host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    """A plugin that is installed with no new client version also causes a
    restart, so that the launcher loads it."""
    clock = Clock()
    installed = Versions(client("1.0"), client("1.0", codex="1.0"))
    run = launcher(
        ctx, host, Rm(ctx), clock, at_start=client("1.0"), installed=installed
    )
    with caplog.at_level(logging.INFO, logger="hyperspace"):
        assert run.run(max_ticks=10) == RESTART
    assert clock.sleeps == 2
    assert "restart for: hyperspace-harness-codex 1.0 (new)" in caplog.text


def test_restart_waits_for_a_version_that_does_not_change(
    ctx: Context, host: Host
) -> None:
    clock = Clock()
    installed = Versions(
        client("1.1"), client("1.2"), client("1.0"), client("1.2"), client("1.2")
    )
    run = launcher(
        ctx, host, Rm(ctx), clock, at_start=client("1.0"), installed=installed
    )
    assert run.run(max_ticks=10) == RESTART
    assert clock.sleeps == 4


@pytest.mark.parametrize(
    ("at_start", "installed"),
    [(None, client("1.1")), (client("1.0"), None), (client("1.0"), client("1.0"))],
)
def test_no_restart_without_a_known_new_installation(
    ctx: Context,
    host: Host,
    at_start: Installation | None,
    installed: Installation | None,
) -> None:
    clock = Clock()
    run = launcher(
        ctx, host, Rm(ctx), clock, at_start=at_start, installed=Versions(installed)
    )
    assert run.run(max_ticks=5) == 0
    assert clock.sleeps == 5


def test_reexec_keeps_the_lock_and_drops_unlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        sys, "orig_argv", ["python", "hyperspace", "launcher", "--unlock"]
    )
    monkeypatch.delenv(LOCK_FD_ENV, raising=False)
    seen: list[tuple[str, list[str], str, bool]] = []

    def execv(path: str, argv: list[str]) -> None:
        seen.append((path, argv, os.environ[LOCK_FD_ENV], os.get_inheritable(lock)))
        raise OSError("no such file")

    monkeypatch.setattr(os, "execv", execv)
    with host_lock(tmp_path, "laptop", tmp_path / "a") as lock:
        assert lock is not None
        reexec(lock)
        assert seen == [
            (sys.executable, ["python", "hyperspace", "launcher"], str(lock), True)
        ]
        # After a failed start, no child process can get the lock.
        assert LOCK_FD_ENV not in os.environ
        assert not os.get_inheritable(lock)


def test_new_process_takes_over_the_lock(tmp_path: Path) -> None:
    child = (
        "import os, sys; from pathlib import Path\n"
        "from hyperspace_client.launch_common import LOCK_FD_ENV, host_lock\n"
        "with host_lock(Path(sys.argv[1]), 'laptop', Path(sys.argv[1]) / 'a') as fd:\n"
        "    print(fd is not None, LOCK_FD_ENV in os.environ)\n"
    )
    with host_lock(tmp_path, "laptop", tmp_path / "a") as lock:
        assert lock is not None
        env = {**os.environ, LOCK_FD_ENV: str(lock)}
        os.set_inheritable(lock, True)
        took = subprocess.run(
            [sys.executable, "-c", child, str(tmp_path)],
            env=env,
            pass_fds=(lock,),
            capture_output=True,
            text=True,
            check=True,
        )
        assert took.stdout.split() == ["True", "False"]
        # A variable with a descriptor that is not open does not give the lock.
        env[LOCK_FD_ENV] = "999"
        refused = subprocess.run(
            [sys.executable, "-c", child, str(tmp_path)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert refused.stdout.split() == ["False", "False"]


def test_reexec_starts_the_same_command_with_the_lock(tmp_path: Path) -> None:
    child = (
        "import os, sys; from pathlib import Path\n"
        "from hyperspace_client.launch_common import LOCK_FD_ENV, host_lock, reexec\n"
        "again = LOCK_FD_ENV in os.environ\n"
        "with host_lock(Path(sys.argv[1]), 'laptop', Path(sys.argv[1])) as fd:\n"
        "    assert fd is not None\n"
        "    if again:\n"
        "        print(os.getpid(), sys.argv[2:])\n"
        "    else:\n"
        "        print(os.getpid(), flush=True)\n"
        "        reexec(fd)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", child, str(tmp_path), "--unlock", "x"],
        capture_output=True,
        text=True,
        check=True,
    )
    first, second = done.stdout.splitlines()
    assert second == f"{first} ['x']"


def test_close_sweep_skips_live_and_not_done(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    live, ready, done, unset = (session(ctx, fake) for _ in range(4))
    for sid in (live, done):
        mark(ctx, sid, "done")
    mark(ctx, ready, "ready")
    for short, sid in (("aa", live), ("bb", ready), ("cc", done), ("dd", unset)):
        job(fake, short, sid)
    job(fake, "ee", "99999999-9999-9999-9999-999999999999")
    host.live = [live]
    rm = Rm(ctx)
    launcher(ctx, host, rm, Clock()).tick()
    assert rm.calls == [["claude", "rm", "cc"]]


def test_close_syncs_before_rm(ctx: Context, fake: FakeClaude, host: Host) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    (path,) = host.find_transcripts(sid)
    fake.write(path, text_reply("the last words"))
    size = path.stat().st_size
    lengths: list[int] = []

    def rm(argv: list[str]) -> tuple[int, str]:
        manifest = ctx.api.manifest(HARNESS, sid)
        (entry,) = [f for f in manifest["files"] if f["path"] == "transcript.jsonl"]
        assert entry["kind"] == "log"
        active = next(g for g in entry["generations"] if g["id"] == entry["active"])
        lengths.append(active["length"])
        return 0, ""

    close_job(ctx, host, job_for(host, fake, "aa", sid), "claude", rm)
    assert lengths == [size]


def test_close_skips_a_queued_reopen(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    done_seq = state(ctx, sid)["status"]["seq"]
    # The user prompted while the server was down: the reopen waits in the
    # queue, and the server still says `done`.
    ctx.state.want_status(
        HARNESS,
        sid,
        {
            "status": "working",
            "source_kind": "hook",
            "explicit": True,
            "base_seq": done_seq,
        },
    )
    job(fake, "aa", sid)
    rm = Rm(ctx)
    launcher(ctx, host, rm, Clock()).tick()
    assert rm.calls == []


def test_the_sweep_stops_the_idle_job_of_a_done_session(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 1000.0)
    now = [1000.0 + IDLE_STOP - 1]
    rm = Rm(ctx)
    run = launcher(ctx, host, rm, Clock(), resume_held=True, wall=lambda: now[0])
    # The turn ended too recently.
    run.sweep(host.live)
    assert rm.calls == []
    now[0] += 1
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]
    # The process stopped: the sweep closes the job as usual.
    host.live, host.idle = [], {}
    run.sweep(host.live)
    assert rm.calls[1:] == [["claude", "rm", "aa"]]


def test_a_workstation_stops_an_idle_done_job(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    rm = Rm(ctx)
    launcher(ctx, host, rm, Clock(), wall=lambda: IDLE_STOP).sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]


MODES: dict[str, dict[str, bool]] = {
    "runner": {"resume_held": True, "stay": True},
    "resume_held": {"resume_held": True},
    "stay": {"stay": True},
    "hook": {},
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("status", "extra", "stops"),
    [
        ("ready", {"reason": "idle"}, {"runner", "resume_held", "stay", "hook"}),
        ("waiting", {"wake": "message"}, {"runner", "stay"}),
        ("waiting", {"wake": "local"}, set[str]()),
        ("working", {}, set[str]()),
        (None, {}, set[str]()),
    ],
)
def test_the_idle_stop_follows_the_status(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    mode: str,
    status: str | None,
    extra: dict[str, str],
    stops: set[str],
) -> None:
    sid = session(ctx, fake)
    if status is not None:
        set_status(ctx, sid, status, **extra)
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    clock = Clock()
    rm = Rm(ctx)
    run = launcher(ctx, host, rm, clock, wall=lambda: clock.t, **MODES[mode])
    clock.t = IDLE_STOP_OPEN - 1
    run.sweep(host.live)
    assert rm.calls == []
    clock.t = IDLE_STOP_OPEN
    run.sweep(host.live)
    assert rm.calls == ([["claude", "stop", "aa"]] if mode in stops else [])


def test_the_idle_stop_reads_the_status_once_for_each_period(
    ctx: Context, fake: FakeClaude, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = session(ctx, fake)
    set_status(ctx, sid, "ready", reason="idle")
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    reads: list[str] = []
    original = ctx.api.state

    def counted(harness: str, session_id: str) -> SessionStateBody:
        reads.append(session_id)
        return original(harness, session_id)

    monkeypatch.setattr(ctx.api, "state", counted)
    clock = Clock()
    rm = Rm(ctx)
    run = launcher(ctx, host, rm, clock, wall=lambda: clock.t)
    # No read before IDLE_STOP, one read at IDLE_STOP, and one each RECHECK.
    while clock.t < IDLE_STOP_OPEN - 60:
        run.sweep(host.live)
        clock.t += 60
    expected = 1 + int((IDLE_STOP_OPEN - 60 - IDLE_STOP) // RECHECK)
    assert len(reads) == expected
    assert rm.calls == []
    # At the idle time of `ready`, the launcher reads the status again before
    # the stop. The status changed on another host, so the process stays.
    set_status(ctx, sid, "waiting", wake="local")
    before = len(reads)
    clock.t = IDLE_STOP_OPEN
    run.sweep(host.live)
    assert len(reads) == before + 1
    assert rm.calls == []
    # A new turn starts a new idle period.
    set_status(ctx, sid, "ready", reason="idle")
    host.idle[sid] = ("aa", clock.t)
    clock.t += IDLE_STOP_OPEN
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]


def test_idle_stop_minutes_zero_stops_only_done_sessions(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    ready, waiting, done = (session(ctx, fake) for _ in range(3))
    set_status(ctx, ready, "ready", reason="idle")
    set_status(ctx, waiting, "waiting", wake="message")
    mark(ctx, done, "done")
    for short, sid in (("aa", ready), ("bb", waiting), ("cc", done)):
        job(fake, short, sid)
        host.idle[sid] = (short, 0.0)
    host.live = [ready, waiting, done]
    rm = Rm(ctx)
    run = launcher(
        ctx, host, rm, Clock(), resume_held=True, idle_stop=0, wall=lambda: 86400.0
    )
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "cc"]]


def test_the_idle_stop_keeps_a_job_with_an_attached_client(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    host.clients = {"aa"}
    rm = Rm(ctx)
    run = launcher(ctx, host, rm, Clock(), wall=lambda: IDLE_STOP)
    run.sweep(host.live)
    assert rm.calls == []
    # The client detached.
    host.clients = set()
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]


def test_the_idle_stop_keeps_a_session_with_a_timer(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    set_status(ctx, sid, "ready", reason="idle")
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    now = IDLE_STOP_OPEN
    ctx.state.add_timer(HARNESS, sid, "cron:7aaf9d08", None)
    ctx.state.add_timer(HARNESS, sid, "wakeup", now - 1)
    rm = Rm(ctx)
    run = launcher(ctx, host, rm, Clock(), resume_held=True, wall=lambda: now)
    run.sweep(host.live)
    assert rm.calls == []
    # CronDelete removed the cron. The wakeup record ended.
    ctx.state.drop_timer(HARNESS, sid, "cron:7aaf9d08")
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]


def test_the_sweep_drops_the_timers_of_a_stopped_process(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    set_status(ctx, sid, "ready", reason="idle")
    job(fake, "aa", sid)
    ctx.state.add_timer(HARNESS, sid, "cron:7aaf9d08", None)
    run = launcher(ctx, host, Rm(ctx), Clock())
    host.live = [sid]
    run.sweep(host.live)
    assert ctx.state.timers(HARNESS, sid, 0.0) == ["cron:7aaf9d08"]
    host.live = []
    run.sweep(host.live)
    assert ctx.state.timers(HARNESS, sid, 0.0) == []


def test_the_idle_stop_keeps_a_session_with_a_queued_reopen(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    set_status(ctx, sid, "ready", reason="idle")
    seq = state(ctx, sid)["status"]["seq"]
    ctx.state.want_status(
        HARNESS,
        sid,
        {
            "status": "working",
            "source_kind": "hook",
            "explicit": False,
            "base_seq": seq,
        },
    )
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    rm = Rm(ctx)
    run = launcher(
        ctx, host, rm, Clock(), resume_held=True, wall=lambda: IDLE_STOP_OPEN
    )
    run.sweep(host.live)
    assert rm.calls == []


def test_a_runner_does_not_resume_a_session_that_the_idle_stop_stopped(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    ready = held_session(ctx, fake, tmp_path / "ws")
    message = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, ready, "ready", reason="idle")
    set_status(ctx, message, "waiting", wake="message")
    for short, sid in (("aa", ready), ("bb", message)):
        job(fake, short, sid)
        host.idle[sid] = (short, 0.0)
    host.live = [ready, message]
    bg = Bg()
    clock = Clock()
    run = runner(ctx, host, bg, clock, wall=lambda: IDLE_STOP_OPEN)
    run.tick()
    stops = [argv for argv in cast(Rm, run.run_rm).calls if argv[1] == "stop"]
    assert stops == [["claude", "stop", "aa"], ["claude", "stop", "bb"]]
    # The processes stopped. The next ticks resume neither session.
    host.live, host.idle = [], {}
    run.tick()
    clock.t += 60
    run.tick()
    assert bg.calls == []


def test_the_sweep_does_not_stop_an_open_or_busy_session(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    ready, busy, other = (session(ctx, fake) for _ in range(3))
    mark(ctx, ready, "ready")
    for sid in (busy, other):
        mark(ctx, sid, "done")
    for short, sid in (("aa", ready), ("bb", busy), ("cc", other)):
        job(fake, short, sid)
    host.live = [ready, busy, other]
    # The idle process of `other` is not the job of the session.
    host.idle = {ready: ("aa", 0.0), other: ("dd", 0.0)}
    clock = Clock()
    rm = Rm(ctx)
    run = launcher(ctx, host, rm, clock, resume_held=True, wall=lambda: IDLE_STOP)
    run.sweep(host.live)
    assert rm.calls == []
    # A `done` from another host: the next check is after RECHECK.
    mark(ctx, ready, "done")
    clock.t += RECHECK - 1
    run.sweep(host.live)
    assert rm.calls == []
    clock.t += 1
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]


def test_the_stop_of_an_idle_job_logs_a_failure(
    ctx: Context, fake: FakeClaude, host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid)
    host.live = [sid]
    host.idle[sid] = ("aa", 0.0)
    rm = Rm(ctx, code=1, output="no such job")
    run = launcher(ctx, host, rm, Clock(), resume_held=True, wall=lambda: IDLE_STOP)
    run.sweep(host.live)
    assert rm.calls == [["claude", "stop", "aa"]]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [f"{sid}: claude stop aa exited with status 1: no such job"]


def test_close_asks_again_after_the_backup(
    ctx: Context, fake: FakeClaude, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    original = launcher_mod.back_up

    def back_up(*args: Any) -> None:
        original(*args)
        mark(ctx, sid, "ready")

    monkeypatch.setattr(launcher_mod, "back_up", back_up)
    rm = Rm(ctx)
    close_job(ctx, host, job_for(host, fake, "aa", sid), "claude", rm)
    assert rm.calls == []


def job_for(host: Host, fake: FakeClaude, short: str, sid: str) -> Any:
    job(fake, short, sid)
    return next(j for j in host.jobs() if j.short == short)


def test_rm_refusal_is_reported_once(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    path = job(fake, "aa", sid)
    rm = Rm(ctx, 1, "\x1b[31merror:\x1b[0m worktree has unpushed commits\nmore\n")
    clock = Clock()
    run = launcher(ctx, host, rm, clock)
    run.tick()
    run.tick()
    clock.t += 10_000
    run.tick()
    assert len(rm.calls) == 1
    blocked = state(ctx, sid)["liveness"]["close_blocked"]
    assert blocked == "error: worktree has unpushed commits"
    assert status_label(state(ctx, sid), 0.0, 1e9) == f"done, not closed: {blocked}"
    # A change of the job's state lets the sweep try again.
    path.write_text(json.dumps({"sessionId": sid, "state": "stopped"}))
    rm.code = 0
    run.tick()
    assert len(rm.calls) == 2
    assert load_unclosed(ctx.state, host) == {}


def test_close_job_waits_for_the_process(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid)
    host.live = [sid]
    clock = Clock()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.sleeps == 3:
            host.live = []

    rm = Rm(ctx)
    close_after_exit(ctx, host, "aa", "claude", rm, sleep=sleep, clock=clock)
    assert rm.calls == [["claude", "rm", "aa"]]


def test_close_job_gives_up_on_a_running_session(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid)
    host.live = [sid]
    clock = Clock()
    rm = Rm(ctx)
    close_after_exit(
        ctx, host, "aa", "claude", rm, wait=30, sleep=clock.sleep, clock=clock
    )
    assert rm.calls == []


def test_hook_heartbeat_leaves_out_the_ending_session(
    ctx: Context, fake: FakeClaude, host: Host
) -> None:
    ending, other = session(ctx, fake), session(ctx, fake)
    host.live = [ending, other]
    launcher(ctx, host, Rm(ctx), Clock()).tick()
    cfg = Config(host="laptop")
    _hook_heartbeat(cfg, ctx, ending, "SessionEnd")
    assert state(ctx, ending)["liveness"]["state"] == "stopped"
    assert state(ctx, other)["liveness"]["state"] == "live"


def test_jobs_skips_unsafe_names(fake: FakeClaude, host: Host) -> None:
    sid = "11111111-1111-1111-1111-111111111111"
    job(fake, "1111aaaa", sid)
    job(fake, "--discard-unpushed", sid)
    job(fake, "bb", "../x")
    (fake.root / "jobs" / "cc").mkdir()
    (fake.root / "jobs" / "cc" / "state.json").write_text("{}")
    # With no local transcript, the session of the job is not known.
    assert [(j.short, j.own_id, j.session_id) for j in host.jobs()] == [
        ("1111aaaa", sid, None)
    ]


def test_single_instance_lock(tmp_path: Path) -> None:
    with host_lock(tmp_path, "laptop", tmp_path / "a") as first:
        assert first
        with host_lock(tmp_path, "laptop", tmp_path / "a") as second:
            assert not second
        with host_lock(tmp_path, "laptop", tmp_path / "b") as other:
            assert other
    with host_lock(tmp_path, "laptop", tmp_path / "a") as again:
        assert again


def test_stay_launcher_takes_over_the_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(launch_common, "TAKEOVER_POLL", 0.01)
    got: list[int | None] = []
    with host_lock(tmp_path, "laptop", tmp_path / "a") as hook:
        assert hook is not None
        assert not takeover_waits(tmp_path, "laptop", tmp_path / "a")

        def stay() -> None:
            with host_lock(tmp_path, "laptop", tmp_path / "a", stays=True) as fd:
                got.append(fd)

        thread = threading.Thread(target=stay)
        thread.start()
        for _ in range(500):
            if takeover_waits(tmp_path, "laptop", tmp_path / "a"):
                break
            thread.join(0.01)
        # The launcher with --stay waits while the other launcher holds the lock.
        assert takeover_waits(tmp_path, "laptop", tmp_path / "a")
        assert got == []
    thread.join(5)
    assert len(got) == 1 and got[0] is not None
    assert not takeover_waits(tmp_path, "laptop", tmp_path / "a")


@pytest.mark.parametrize("stays", [False, True])
def test_stay_launcher_does_not_wait_for_a_stay_launcher(
    tmp_path: Path, stays: bool
) -> None:
    with host_lock(tmp_path, "laptop", tmp_path / "a", stays=True) as first:
        assert first is not None
        with host_lock(tmp_path, "laptop", tmp_path / "a", stays=stays) as second:
            assert second is None
        assert not takeover_waits(tmp_path, "laptop", tmp_path / "a")


def test_running_limit_is_the_limit_of_the_lock_holder(tmp_path: Path) -> None:
    child = (
        "import sys; from pathlib import Path\n"
        "from hyperspace_client.launch_common import host_lock\n"
        "d = Path(sys.argv[1])\n"
        "with host_lock(d, 'laptop', d / 'a', max_sessions=25) as fd:\n"
        "    print(fd is not None, flush=True)\n"
        "    sys.stdin.read()\n"
    )
    assert running_limit(tmp_path, "laptop", tmp_path / "a") is None
    proc = subprocess.Popen(
        [sys.executable, "-c", child, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        assert proc.stdout.readline().strip() == "True"
        assert running_limit(tmp_path, "laptop", tmp_path / "a") == 25
        assert running_limit(tmp_path, "laptop", tmp_path / "b") is None
    finally:
        proc.stdin.close()
        proc.wait(10)
    # The file still has the limit, but its launcher does not run.
    assert running_limit(tmp_path, "laptop", tmp_path / "a") is None


def test_launcher_stops_for_a_takeover(ctx: Context, host: Host) -> None:
    run = Launcher(ctx, host, FAKE, 60, None, takeover=lambda: True)

    def tick() -> list[str]:
        raise AssertionError("no tick after a takeover request")

    run.tick = tick
    assert run.run(max_ticks=3) == 0


@pytest.mark.parametrize(
    ("argv", "checks"), [([], True), (["--stay"], False), (["--runner"], False)]
)
def test_only_a_launcher_without_stay_stops_for_a_takeover(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    tmp_path: Path,
    argv: list[str],
    checks: bool,
) -> None:
    monkeypatch.setenv("HYPERSPACE_LAUNCHER_MAX_SESSIONS", "25")
    seen: list[Group] = []
    code, _, _ = start_launcher(monkeypatch, server, tmp_path, argv, seen=seen)
    assert code == 0
    assert (not seen[0].stays) == checks
    (path,) = (tmp_path / "xdg").rglob("launcher--*.lock")
    holder = json.loads(path.read_text())
    assert (holder["stays"], holder["max_sessions"]) == (not checks, 25)


def test_off_switch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HYPERSPACE_LAUNCHER", "off")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    # With no server URL, a launcher that did not stop at once would fail.
    assert main(["launcher", "--stay"]) == 0
    assert not (tmp_path / "state" / "hyperspace" / "locks").exists()


class Flaky:
    """Make the first calls of a method of `api` raise `errors`, in order."""

    def __init__(self, api: Api, name: str, *errors: Exception) -> None:
        self.real = getattr(api, name)
        self.errors = list(errors)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.errors:
            raise self.errors.pop(0)
        return self.real(*args, **kwargs)


def start_launcher(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    tmp_path: Path,
    argv: list[str],
    config: str = "",
    result: int = 0,
    seen: list[Group] | None = None,
    **errors: list[Exception],
) -> tuple[int, list[float], list[str]]:
    """Run `hyperspace launcher` with the in-process server and the
    config.toml text `config`, where the API methods in `errors` fail
    first. Return the exit code, the sleeps, and the options of the
    launcher that ran."""
    config_path = tmp_path / "config.toml"
    if config:
        config_path.write_text(config)
    for name, value in {
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "HYPERSPACE_CONFIG": str(config_path),
        "HYPERSPACE_URL": "http://127.0.0.1:9",
        "HYPERSPACE_TOKEN": "unused",
        "HYPERSPACE_HOST": "laptop",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
    }.items():
        monkeypatch.setenv(name, value)
    api = server.api("laptop")
    for name, failures in errors.items():
        monkeypatch.setattr(api, name, Flaky(api, name, *failures))

    def context(cfg: Config, state: State) -> Context:
        return Context(api=api, state=state, adapter=ClaudeCode(), host=cfg.host)

    sleeps: list[float] = []
    ran: list[str] = []

    def group_run(self: Group, max_ticks: int | None = None) -> int:
        # Record the options of the Claude Code driver, and stop.
        for ticker in self.running():
            run = cast(Ticker, ticker).driver
            if isinstance(run, Launcher):
                options = [o for o in ("stay", "resume_held") if getattr(run, o)]
                ran.append("+".join(options) or "hook")
                if seen is not None:
                    seen.append(self)
                return result
        return 1

    check = Group.check

    def group_check(self: Group) -> None:
        for slot in self.slots:
            if slot.harness == HARNESS:
                # CI has no `claude` on the PATH.
                slot.unavailable = None
        check(self)

    monkeypatch.setattr("hyperspace_client.cli._context", context)
    monkeypatch.setattr(Group, "check", group_check)
    monkeypatch.setattr(Group, "run", group_run)
    monkeypatch.setattr("time.sleep", sleeps.append)
    return main(["launcher", *argv]), sleeps, ran


@pytest.mark.parametrize(
    ("argv", "options", "idle_exit"),
    [
        ([], "hook", True),
        (["--stay"], "stay", False),
        (["--resume-held"], "resume_held", True),
        (["--stay", "--resume-held"], "stay+resume_held", False),
        (["--runner"], "stay+resume_held", False),
    ],
)
def test_launcher_options(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    argv: list[str],
    options: str,
    idle_exit: bool,
) -> None:
    seen: list[Launcher] = []
    code, _, ran = start_launcher(monkeypatch, server, tmp_path, argv, seen=seen)
    assert (code, ran) == (0, [options])
    assert (seen[0].idle_exit is not None) == idle_exit
    deprecated = [r for r in caplog.records if "deprecated" in r.getMessage()]
    assert len(deprecated) == (1 if argv == ["--runner"] else 0)


def test_the_registration_sends_a_fixed_kind(ctx: Context, server: Server) -> None:
    # Only for servers before the launcher options spec, which refuse a
    # registration without a valid kind.
    requests: list[httpx.Request] = []
    server.clients[0].event_hooks["request"].append(requests.append)
    register_host(ctx, force=True)
    (body,) = [json.loads(r.content) for r in requests if r.method == "PUT"]
    assert body["kind"] == "workstation"


@pytest.mark.parametrize("argv", [["--runner"], ["--stay"]])
def test_launcher_waits_for_the_server_at_start(
    monkeypatch: pytest.MonkeyPatch, server: Server, tmp_path: Path, argv: list[str]
) -> None:
    code, sleeps, ran = start_launcher(
        monkeypatch,
        server,
        tmp_path,
        argv,
        register_host=[
            httpx.ConnectError("refused"),
            # The HTTPS proxy is not available.
            httpx.ProxyError("503 Service Unavailable"),
            ApiError(502, "bad_gateway"),
        ],
        whoami=[httpx.ReadTimeout("timeout")],
    )
    assert code == 0
    assert ran == ["stay+resume_held" if argv == ["--runner"] else "stay"]
    assert sleeps == [START_RETRY, 2 * START_RETRY, 4 * START_RETRY, 8 * START_RETRY]


def test_launcher_restart_keeps_the_host_lock(
    monkeypatch: pytest.MonkeyPatch, server: Server, tmp_path: Path
) -> None:
    held: list[bool] = []

    def fake_reexec(lock: int) -> None:
        # At the exec, the old process holds the lock, so no other launcher gets it.
        (path,) = (tmp_path / "xdg").rglob("launcher--*.lock")
        other = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(True)
        finally:
            os.close(other)

    monkeypatch.setattr("hyperspace_client.launch_common.reexec", fake_reexec)
    code, _, ran = start_launcher(
        monkeypatch, server, tmp_path, ["--stay"], result=RESTART
    )
    # This `reexec` returns, as after a failed start: the launcher stops, and
    # the service manager starts it again.
    assert (code, ran, held) == (RESTART, ["stay"], [True])


def test_launcher_start_fails_at_once_for_a_bad_credential(
    monkeypatch: pytest.MonkeyPatch, server: Server, tmp_path: Path
) -> None:
    code, sleeps, ran = start_launcher(
        monkeypatch,
        server,
        tmp_path,
        ["--runner"],
        register_host=[ApiError(401, "unauthorized")],
    )
    assert (code, sleeps, ran) == (1, [], [])


@pytest.mark.parametrize(
    "error",
    [
        # For example, a token with a newline is not a valid header value.
        httpx.LocalProtocolError("Illegal header value"),
        httpx.UnsupportedProtocol("Request URL has an unsupported protocol"),
        httpx.TooManyRedirects("Exceeded maximum allowed redirects."),
        httpx.ProxyError("407 Proxy Authentication Required"),
        httpx.ProxyError("Invalid username/password"),
        httpx.DecodingError("Error -3 while decompressing data"),
        PermissionError("permission denied"),
    ],
)
def test_launcher_start_fails_at_once_for_a_local_error(
    monkeypatch: pytest.MonkeyPatch, server: Server, tmp_path: Path, error: Exception
) -> None:
    code, sleeps, ran = start_launcher(
        monkeypatch, server, tmp_path, ["--runner"], register_host=[error]
    )
    assert (code, sleeps, ran) == (1, [], [])


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ConnectTimeout("timeout"), True),
        (httpx.ReadTimeout("timeout"), True),
        (httpx.WriteTimeout("timeout"), True),
        (httpx.PoolTimeout("timeout"), True),
        (httpx.ReadError("reset"), True),
        (httpx.WriteError("broken pipe"), True),
        (httpx.RemoteProtocolError("Server disconnected"), True),
        (httpx.ProxyError("502 Bad Gateway"), True),
        (httpx.ProxyError("503 Service Unavailable"), True),
        (httpx.ProxyError("504 Gateway Timeout"), True),
        (httpx.ProxyError("Proxy Server could not connect: Connection refused."), True),
        (httpx.ProxyError("407 Proxy Authentication Required"), False),
        (httpx.ProxyError("407"), False),
        (httpx.ProxyError("Invalid username/password"), False),
        (
            httpx.ProxyError(
                "Requested USERNAME/PASSWORD from proxy server, "
                "but got NO ACCEPTABLE METHODS."
            ),
            False,
        ),
        (ApiError(500, "error"), True),
        (ApiError(503, "unavailable"), True),
        (ApiError(408, "timeout"), True),
        (ApiError(429, "rate_limited"), True),
        (ApiError(400, "bad_request"), False),
        (ApiError(401, "unauthorized"), False),
        (ApiError(403, "forbidden"), False),
        (ApiError(404, "not_found"), False),
        (httpx.LocalProtocolError("Illegal header value"), False),
        (httpx.UnsupportedProtocol("unsupported"), False),
        (httpx.TooManyRedirects("redirects"), False),
        (httpx.InvalidURL("invalid"), False),
        (OSError("no space left on device"), False),
    ],
)
def test_temporary_errors(error: Exception, expected: bool) -> None:
    assert launch_common.temporary(error) is expected


_SOCKS_FAIL = b"\x05%c\x00\x01\x00\x00\x00\x00\x00\x00"


def proxy_error(proxy: str, url: str, replies: list[bytes]) -> httpx.ProxyError:
    """Return the httpx.ProxyError for a request through a fake proxy on
    loopback. For each reply, the proxy first reads one message from the
    client. After the last reply, it closes the connection."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            for reply in replies:
                connection.recv(4096)
                connection.sendall(reply)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    try:
        with (
            httpx.Client(proxy=proxy.format(port=port), timeout=10) as client,
            pytest.raises(httpx.ProxyError) as caught,
        ):
            client.get(url)
    finally:
        thread.join(timeout=10)
        listener.close()
    return caught.value


@pytest.mark.parametrize(
    ("proxy", "replies", "message", "expected"),
    [
        # The SOCKS proxy refuses the authentication method.
        (
            "socks5://user:secret@127.0.0.1:{port}",
            [b"\x05\xff"],
            (
                "Requested USERNAME/PASSWORD from proxy server, "
                "but got NO ACCEPTABLE METHODS."
            ),
            False,
        ),
        (
            "socks5://127.0.0.1:{port}",
            [b"\x05\xff"],
            (
                "Requested NO AUTHENTICATION REQUIRED from proxy server, "
                "but got NO ACCEPTABLE METHODS."
            ),
            False,
        ),
        # The SOCKS proxy requires a credential that the client does not send.
        (
            "socks5://127.0.0.1:{port}",
            [b"\x05\x02"],
            (
                "Requested NO AUTHENTICATION REQUIRED from proxy server, "
                "but got USERNAME/PASSWORD."
            ),
            False,
        ),
        # The SOCKS proxy refuses the credential.
        (
            "socks5://user:wrong@127.0.0.1:{port}",
            [b"\x05\x02", b"\x01\x01"],
            "Invalid username/password",
            False,
        ),
        # The SOCKS proxy cannot connect to the server.
        (
            "socks5://127.0.0.1:{port}",
            [b"\x05\x00", _SOCKS_FAIL % 1],
            "Proxy Server could not connect: General SOCKS server failure.",
            True,
        ),
        (
            "socks5://user:secret@127.0.0.1:{port}",
            [b"\x05\x02", b"\x01\x00", _SOCKS_FAIL % 5],
            "Proxy Server could not connect: Connection refused.",
            True,
        ),
        # The HTTP proxy refuses the CONNECT.
        (
            "http://127.0.0.1:{port}",
            [
                (
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="proxy"\r\n'
                    b"Content-Length: 0\r\n\r\n"
                )
            ],
            "407 Proxy Authentication Required",
            False,
        ),
        *(
            (
                "http://127.0.0.1:{port}",
                [b"HTTP/1.1 %s\r\nContent-Length: 0\r\n\r\n" % status],
                status.decode(),
                True,
            )
            for status in (b"502 Bad Gateway", b"503 Service Unavailable")
        ),
    ],
)
def test_temporary_proxy_errors_from_the_transport(
    proxy: str, replies: list[bytes], message: str, expected: bool
) -> None:
    error = proxy_error(proxy, "https://127.0.0.1:1/", replies)
    assert str(error) == message
    assert launch_common.temporary(error) is expected


def test_workstation_launcher_start_does_not_wait(
    monkeypatch: pytest.MonkeyPatch, server: Server, tmp_path: Path
) -> None:
    code, sleeps, ran = start_launcher(
        monkeypatch,
        server,
        tmp_path,
        [],
        register_host=[httpx.ConnectError("refused")],
    )
    assert (code, sleeps, ran) == (1, [], [])


def test_launcher_start_needs_a_server_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("HYPERSPACE_URL", raising=False)
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    assert main(["launcher", "--runner"]) == 2
    assert sleeps == []


def test_run_rm_reports_the_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "fail")
    code, output = run_rm([sys.executable, FAKE, "rm", "aa"])
    assert code == 1
    assert "worktree has unpushed commits" in output


# --- Runner mode -------------------------------------------------------------


class Bg:
    """A fake `claude --bg --resume` that records each call and its cwd."""

    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls: list[tuple[list[str], str]] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        self.calls.append((argv, cwd))
        return RunResult(self.code, "" if self.code == 0 else "no such session")


def set_status(ctx: Context, sid: str, status: str, **extra: str) -> None:
    current = ctx.api.state(HARNESS, sid).get("status")
    body: dict[str, Any] = {
        "status": status,
        "source_kind": "hook",
        "explicit": False,
        "base_seq": current["seq"] if current else 0,
        **extra,
    }
    ctx.api.add_status(HARNESS, sid, body)  # pyright: ignore[reportArgumentType]


def held_session(ctx: Context, fake: FakeClaude, workspace: Path) -> str:
    """A session in `workspace`, synced, so that this host holds its lease."""
    workspace.mkdir(parents=True, exist_ok=True)
    path = fake.transcript(str(workspace))
    fake.write(path, prompt("hi"), text_reply())
    found = ctx.adapter.session_for_transcript(path)
    assert found is not None
    Syncer(ctx, found, str(workspace)).run()
    return found.session_id


def runner(ctx: Context, host: Host, bg: Bg, clock: Clock, **kw: Any) -> Launcher:
    return launcher(
        ctx,
        host,
        Rm(ctx),
        clock,
        resume_held=True,
        stay=kw.pop("stay", True),
        claude_args=kw.pop("claude_args", ["--model", "opus"]),
        workspace=kw.pop("workspace", "/nonexistent"),
        run_claude=bg,
        **kw,
    )


def _summary(
    status: dict[str, Any] | None,
    lease: dict[str, Any] | None = None,
    liveness: dict[str, Any] | None = None,
) -> SessionSummary:
    state: dict[str, Any] = {
        "state": "normal",
        "lease": lease or {"state": "held", "host": "agent-1", "since": "t"},
    }
    if status is not None:
        state["status"] = {
            "seq": 1,
            "source": {"kind": "hook", "host": "agent-1"},
            "explicit": False,
            "received": "t",
            **status,
        }
    if liveness is not None:
        state["liveness"] = liveness
    return {  # pyright: ignore[reportReturnType]
        "harness": HARNESS,
        "session_id": "s1",
        "metadata": {},
        "state": state,
    }


@pytest.mark.parametrize(
    ("summary", "running", "expected"),
    [
        (_summary({"status": "working"}), False, RESUME_WORKING),
        (_summary({"status": "working"}), True, None),
        (_summary({"status": "waiting", "wake": "local"}), False, RESUME_WAITING),
        (_summary({"status": "waiting", "wake": "message"}), False, None),
        (_summary({"status": "ready", "reason": "asked"}), False, None),
        (_summary({"status": "ready", "reason": "idle"}), False, None),
        (_summary({"status": "done"}), False, None),
        (_summary(None), False, None),
        (
            _summary(
                {"status": "working"},
                lease={"state": "reserved", "host": "agent-1", "since": "t"},
            ),
            False,
            None,
        ),
        (
            _summary(
                {"status": "working"},
                lease={"state": "held", "host": "laptop", "since": "t"},
            ),
            False,
            None,
        ),
        (
            _summary(
                {"status": "working"},
                liveness={"state": "live", "host": "laptop", "since": "t"},
            ),
            False,
            None,
        ),
        (
            _summary(
                {"status": "working"},
                liveness={"state": "live", "host": "agent-1", "since": "t"},
            ),
            False,
            None,
        ),
        (
            _summary(
                {"status": "working"},
                liveness={"state": "stopped", "host": "laptop", "since": "t"},
            ),
            False,
            RESUME_WORKING,
        ),
    ],
)
def test_needs_process_table(
    summary: SessionSummary, running: bool, expected: str | None
) -> None:
    assert needs_process(summary, "agent-1", running) == expected


def test_boot_resumes_interrupted_only(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    ws = tmp_path / "ws"
    working, local, message, ready, done, unset = (
        held_session(ctx, fake, ws) for _ in range(6)
    )
    set_status(ctx, working, "working")
    set_status(ctx, local, "waiting", wake="local")
    set_status(ctx, message, "waiting", wake="message")
    set_status(ctx, ready, "ready", reason="asked")
    set_status(ctx, done, "done")
    bg = Bg()
    assert runner(ctx, host, bg, Clock()).run(max_ticks=1) == 0
    calls = {argv[5]: (argv, cwd) for argv, cwd in bg.calls}
    assert set(calls) == {working, local}
    argv, cwd = calls[working]
    assert argv == [
        "claude",
        "--model",
        "opus",
        "--bg",
        "--resume",
        working,
        RESUME_WORKING,
    ]
    assert calls[local][0][-1] == RESUME_WAITING
    assert cwd == str(ws)
    assert unset not in calls


def test_the_resume_keeps_the_sessions_effort(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    fake.write(host.find_transcripts(sid)[0], {**text_reply(), "effort": "low"})
    bg = Bg()
    args = ["--effort", "high", "--model", "opus", "--effort=max"]
    run = runner(ctx, host, bg, Clock(), claude_args=args)
    assert run.resume(sid, RESUME_WORKING) is True
    assert bg.calls[0][0] == [
        "claude",
        "--model",
        "opus",
        "--effort",
        "low",
        "--bg",
        "--resume",
        sid,
        RESUME_WORKING,
    ]


def test_a_plain_resume_leaves_the_model_to_the_transcript(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    fake.write(host.find_transcripts(sid)[0], {**text_reply(), "requestedModel": "x"})
    bg = Bg()
    run = runner(ctx, host, bg, Clock(), claude_args=["--agent", "a"])
    assert run.resume(sid, RESUME_WORKING) is True
    assert "--model" not in bg.calls[-1][0]


def test_a_resume_starts_in_the_lease_workspace(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    launch = tmp_path / "ws"
    sid = held_session(ctx, fake, launch)
    set_status(ctx, sid, "working")
    # The session was last resumed in a worktree that it entered by path,
    # which the runner does not trust.
    worktree = launch / "repo" / ".claude" / "worktrees" / "w"
    worktree.mkdir(parents=True)
    record = ctx.state.session(HARNESS, sid)
    record.workspace = str(worktree)
    ctx.state.save_session(record)
    bg = Bg()
    clock = Clock()
    run = runner(ctx, host, bg, clock)
    run.tick()
    assert [cwd for _, cwd in bg.calls] == [str(launch)]
    # Without the lease workspace on this host, the recorded workspace.
    assert run.resume(sid, RESUME_WORKING, str(tmp_path / "gone")) is True
    assert bg.calls[-1][1] == str(worktree)


def test_running_session_is_not_resumed(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    host.live = [sid]
    bg = Bg()
    run = runner(ctx, host, bg, Clock())
    run.tick()
    assert bg.calls == []
    # The process stops: the next tick resumes the session.
    host.live = []
    run.tick()
    assert [argv[5] for argv, _ in bg.calls] == [sid]


def test_session_live_from_another_config_dir_is_not_resumed(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    # A second config directory on this host runs the session. The
    # launcher's own `is_running` cannot see that process.
    other = Host(tmp_path / "other-claude")
    launcher_mod.send_heartbeat(ctx, other, [sid], 60)
    assert state(ctx, sid)["liveness"]["host"] == "laptop"  # pyright: ignore[reportTypedDictNotRequiredAccess]
    bg = Bg()
    run = runner(ctx, host, bg, Clock())
    run.tick()
    assert bg.calls == []
    # The other process stops: the next tick resumes the session.
    launcher_mod.send_heartbeat(ctx, other, [], 60)
    run.tick()
    assert [argv[5] for argv, _ in bg.calls] == [sid]


def test_own_live_from_before_a_restart_does_not_block_the_resume(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    # The heartbeat of this config directory before the runner restarted.
    launcher_mod.send_heartbeat(ctx, host, [sid], 60)
    bg = Bg()
    runner(ctx, host, bg, Clock()).tick()
    assert [argv[5] for argv, _ in bg.calls] == [sid]


def test_resume_limit(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    bg = Bg(code=1)
    clock = Clock()
    run = runner(ctx, host, bg, clock)
    for _ in range(MAX_RESUMES + 3):
        run.tick()
        clock.t += 60
    assert len(bg.calls) == MAX_RESUMES
    # One error at the limit, not one at each tick.
    limit = [r for r in caplog.records if "times in an hour" in r.getMessage()]
    assert [r.levelno for r in limit] == [logging.ERROR]
    assert f"{sid}: resumed {MAX_RESUMES} times in an hour" in limit[0].getMessage()
    clock.t += 3600
    run.tick()
    assert len(bg.calls) == MAX_RESUMES + 1
    assert sid not in run._limited  # pyright: ignore[reportPrivateUsage]


def test_resumes_wait_while_the_host_runs_max_sessions(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name in ("a", "b", "c"):
        set_status(ctx, held_session(ctx, fake, tmp_path / name), "working")
    bg = Bg()
    run = runner(ctx, host, bg, Clock(), max_sessions=3)
    # One process runs already, for example the runner's resident session.
    monkeypatch.setattr(run.adapter, "live_processes", lambda *_: [["resident"]])
    run.tick()
    assert len(bg.calls) == 2
    run.tick()
    warnings = [r for r in caplog.records if "resumes wait" in r.getMessage()]
    assert len(warnings) == 1
    assert "3 Claude Code processes run (at most 3); 1 resumes" in (
        warnings[0].getMessage()
    )
    # The resumes that wait do not count toward the resume limit.
    assert sum(len(d) for d in run._resumes.values()) == 4  # pyright: ignore[reportPrivateUsage]


def claude_code(cfg: Config) -> dict[str, Any]:
    """The settings of the harness `claude-code`."""
    return cfg.harness_settings(registry.get("claude-code"))


def test_idle_stop_minutes_config(tmp_path: Path) -> None:
    none = tmp_path / "none.toml"
    assert claude_code(load({}, none))["idle_stop_minutes"] == 65
    assert (
        claude_code(load({"HYPERSPACE_IDLE_STOP_MINUTES": "0"}, none))[
            "idle_stop_minutes"
        ]
        == 0
    )
    toml = tmp_path / "config.toml"
    toml.write_text("idle_stop_minutes = 90\n")
    assert claude_code(load({}, toml))["idle_stop_minutes"] == 90
    for bad in ("idle_stop_minutes = -1\n", "idle_stop_minutes = 1.5\n"):
        toml.write_text(bad)
        with pytest.raises(ConfigError, match="idle_stop_minutes"):
            claude_code(load({}, toml))
    with pytest.raises(ConfigError, match="idle_stop_minutes"):
        claude_code(load({"HYPERSPACE_IDLE_STOP_MINUTES": "soon"}, none))


def test_launcher_max_sessions_config(tmp_path: Path) -> None:
    none = tmp_path / "none.toml"
    assert load({}, none).launcher_max_sessions == 10
    assert (
        load({"HYPERSPACE_LAUNCHER_MAX_SESSIONS": "4"}, none).launcher_max_sessions == 4
    )
    toml = tmp_path / "config.toml"
    toml.write_text("launcher_max_sessions = 2\n")
    assert load({}, toml).launcher_max_sessions == 2
    for bad in ("launcher_max_sessions = 0\n", 'launcher_max_sessions = "x"\n'):
        toml.write_text(bad)
        with pytest.raises(ConfigError, match="launcher_max_sessions"):
            load({}, toml)
    with pytest.raises(ConfigError, match="launcher_max_sessions"):
        load({"HYPERSPACE_LAUNCHER_MAX_SESSIONS": "-1"}, none)


def test_run_bg_adds_the_environment(tmp_path: Path) -> None:
    out = tmp_path / "env"
    argv = [
        sys.executable,
        "-c",
        f"import os; open({str(out)!r}, 'w').write(os.environ['X_TEST'])",
    ]
    assert run_bg(argv, str(tmp_path), 30, {"X_TEST": "v"}).returncode == 0
    assert out.read_text() == "v"


@pytest.mark.parametrize(
    ("config", "names"),
    [
        ("", None),
        ('launcher_secret_env = ["RELAY_TOKEN"]\n', "launcher_secret_env"),
        (
            "launcher_secret_env = 1\n[launcher_env]\nRELAY_TOKEN = 2\n",
            "launcher_env and launcher_secret_env",
        ),
    ],
)
def test_launcher_warns_at_start_about_removed_options(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    config: str,
    names: str | None,
) -> None:
    # A removed option must not stop the load of config.toml, even with a
    # value of the wrong type, because a hook must not fail.
    code, _, ran = start_launcher(monkeypatch, server, tmp_path, ["--stay"], config)
    assert (code, ran) == (0, ["stay"])
    warnings = [r.getMessage() for r in caplog.records if "removed" in r.getMessage()]
    if names is None:
        assert warnings == []
    else:
        assert len(warnings) == 1
        pronoun = "them" if " and " in names else "it"
        assert warnings[0] == (
            f"launcher: config.toml has {names}, which a release removed; the "
            f"launcher ignores {pronoun}. A plugin that needs a value must read it "
            "from its own configuration"
        )


def job_bg(
    fake: FakeClaude, monkeypatch: pytest.MonkeyPatch, job_state: object
) -> Runner:
    """A `claude --bg` that runs the fake, which makes a new job with
    `job_state` in its state.json."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "job")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake.root))
    raw = job_state if isinstance(job_state, str) else json.dumps(job_state)
    monkeypatch.setenv("FAKE_CLAUDE_JOB_STATE", raw)

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        return run_bg([sys.executable, FAKE, *argv[1:]], cwd, timeout, env)

    return bg


# The detail that Claude Code 2.1.301 wrote when a channel option took the
# first message as a channel spec, with an escape sequence and more text.
CRASH = "exit 1 before init \u2014 \x1b[31mError:\x1b[0m bad channel spec " + "x" * 600


def test_a_job_that_fails_at_its_start_is_a_failed_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    bg = job_bg(fake, monkeypatch, {"state": "failed", "detail": CRASH})
    clock = Clock()
    run = runner(ctx, host, Bg(), clock)
    run.run_claude = bg
    assert run.resume(sid, RESUME_WORKING) is False
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "failed at its start: exit 1 before init" in warnings[0]
    assert "bad channel spec" in warnings[0]
    assert "\x1b" not in warnings[0]
    assert len(warnings[0]) < 400
    assert "resumed in" not in caplog.text
    # The failed start counts toward the limit of resumes.
    for _ in range(MAX_RESUMES + 2):
        run.tick()
        clock.t += 60
    assert len(list((fake.root / "jobs").iterdir())) == MAX_RESUMES


def test_a_job_that_fails_after_some_polls_is_a_failed_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    monkeypatch.setenv("FAKE_CLAUDE_JOB", "j1")
    bg = job_bg(fake, monkeypatch, {"state": "working", "detail": "starting\u2026"})
    clock = Clock()
    path = fake.root / "jobs" / "j1" / "state.json"
    tick = clock.sleep

    def sleep(seconds: float) -> None:
        tick(seconds)
        if clock.sleeps == 3:
            path.write_text(json.dumps({"state": "failed", "detail": "exit 1"}))

    run = runner(ctx, host, Bg(), clock)
    run.run_claude = bg
    run.sleep = sleep
    assert run.resume(sid, RESUME_WORKING) is False
    assert clock.sleeps == 3


@pytest.mark.parametrize(
    ("job_state", "waits"),
    [
        # The process started.
        ({"state": "working", "detail": "Reading files"}, False),
        ({"state": "blocked", "detail": "starting\u2026"}, False),
        # The process does not start in the time of the check.
        ({"state": "working", "detail": "starting\u2026"}, True),
        # The launcher cannot read the job's state.
        ("not json", True),
        ({"detail": "exit 1"}, True),
    ],
)
def test_a_job_that_does_not_fail_at_its_start_is_resumed(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    job_state: object,
    waits: bool,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    clock = Clock()
    run = runner(ctx, host, Bg(), clock)
    run.run_claude = job_bg(fake, monkeypatch, job_state)
    assert run.resume(sid, RESUME_WORKING) is True
    assert f"{sid}: resumed in" in caplog.text
    assert (clock.t >= START_CHECK) == waits
    assert clock.t < START_CHECK + 1


def test_new_job_finds_the_job_of_the_resume(fake: FakeClaude) -> None:
    sid, other = str(uuid.uuid4()), str(uuid.uuid4())
    job(fake, "old", sid)
    before = fake.adapter.job_names()
    assert fake.adapter.new_job(before, sid) is None
    # One new job: its state does not have to name the session.
    job(fake, "a1", other)
    assert fake.adapter.new_job(before, sid) == "a1"
    # Two new jobs: only the one whose state names the session.
    job(fake, "b2", other, resumeSessionId=sid)
    assert fake.adapter.new_job(before, sid) == "b2"
    job(fake, "c3", sid)
    assert fake.adapter.new_job(before, sid) is None


def fake_jobs(fake: FakeClaude, monkeypatch: pytest.MonkeyPatch, run: Launcher) -> None:
    """Make `run` use the fake for `claude --bg` and `claude rm`, with the
    job records of Claude Code 2.1.301."""
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake.root))

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        return run_bg([sys.executable, FAKE, *argv[1:]], cwd, timeout, env)

    def rm(argv: list[str]) -> tuple[int, str]:
        return run_rm([sys.executable, FAKE, *argv[1:]])

    run.run_claude = bg
    run.run_rm = rm


def job_ids(fake: FakeClaude) -> dict[str, str]:
    """Job name to the job's own id."""
    return {j.short: j.own_id for j in fake.adapter.jobs()}


def test_a_stopped_job_is_removed_so_the_resume_keeps_the_id(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    # The job record from before the runner restarted.
    job(fake, sid[:8], sid, state="stopped")
    transcripts = host.find_transcripts(sid)
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    assert run.resume(sid, RESUME_WORKING) is True
    assert job_ids(fake) == {sid[:8]: sid}
    assert host.find_transcripts(sid) == transcripts
    assert len(list(transcripts[0].parent.glob("*.jsonl"))) == 1
    assert f"removed the job {sid[:8]}" in caplog.text
    assert "copied" not in caplog.text


def test_the_fake_copies_a_session_that_has_a_job_record_for_options(
    ctx: Context, fake: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    job(fake, sid[:8], sid, state="stopped")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake.root))
    argv = [sys.executable, FAKE, "--bg", "--resume", sid, "hi"]
    assert run_bg(argv, str(tmp_path), 30).returncode == 0
    assert job_ids(fake) == {sid[:8]: sid}
    argv[2:2] = ["--model", "opus"]
    result = run_bg(argv, str(tmp_path), 30)
    assert result.returncode == 0
    copy = next(own for short, own in job_ids(fake).items() if short != sid[:8])
    assert f"started a copy as {copy[:8]}" in result.output
    assert fake.adapter.find_transcripts(copy)


def test_the_fake_wakes_a_job_into_the_session_that_it_continues(
    ctx: Context, fake: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code 2.1.301 `claude --bg --resume <sid>` with no options wakes
    # the job `<sid short>` into the session `other` that it continues
    # (measured on 2026-12-02).
    sid, other, path = moved_job(ctx, fake, tmp_path)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "resume")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake.root))
    argv = [sys.executable, FAKE, "--bg", "--resume", sid]
    assert run_bg(argv, str(tmp_path), 30).returncode == 0
    assert job_ids(fake) == {sid[:8]: sid}
    assert json.loads(path.read_text())["resumeSessionId"] == other


def test_a_refused_rm_blocks_the_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    job(fake, sid[:8], sid, state="stopped")
    clock = Clock()
    run = runner(ctx, host, Bg(), clock)
    fake_jobs(fake, monkeypatch, run)
    monkeypatch.setenv("FAKE_CLAUDE_RM", "refuse")
    calls: list[list[str]] = []
    rm = run.run_rm

    def counted(argv: list[str]) -> tuple[int, str]:
        calls.append(argv)
        return rm(argv)

    run.run_rm = counted
    assert run.resume(sid, RESUME_WORKING) is False
    assert job_ids(fake) == {sid[:8]: sid}
    assert len(list(host.find_transcripts(sid)[0].parent.glob("*.jsonl"))) == 1
    assert f"claude rm {sid[:8]}: error: job has unpushed commits" in caplog.text
    # Failed removals have their own limit, not the process start limit.
    for _index in range(6):
        deadline, wait, _ = run._rm_backoff[sid]  # pyright: ignore[reportPrivateUsage]
        clock.t = deadline - 0.01
        before = len(calls)
        assert not run.resume(sid, RESUME_WORKING)
        assert len(calls) == before
        clock.t = deadline
        assert not run.resume(sid, RESUME_WORKING)
        assert run._rm_backoff[sid][1] == min(wait * 2, 900)  # pyright: ignore[reportPrivateUsage]
    assert not run._resumes[sid]  # pyright: ignore[reportPrivateUsage]
    assert "resumed 5 times" not in caplog.text
    assert caplog.text.count("not resumed: claude rm") == 1
    clock.t = run._rm_backoff[sid][0]  # pyright: ignore[reportPrivateUsage]
    run.run_rm = lambda argv: (1, "a different refusal")
    assert not run.resume(sid, RESUME_WORKING)
    assert caplog.text.count("not resumed: claude rm") == 2
    clock.t += 901
    assert not run.resume(sid, RESUME_WORKING)
    assert caplog.text.count("not resumed: claude rm") == 3
    assert run._rm_backoff[sid][1] == run.interval  # pyright: ignore[reportPrivateUsage]
    run.run_rm = counted
    monkeypatch.setenv("FAKE_CLAUDE_RM", "ok")
    clock.t = run._rm_backoff[sid][0]  # pyright: ignore[reportPrivateUsage]
    assert run.resume(sid, RESUME_WORKING)
    assert sid not in run._rm_backoff  # pyright: ignore[reportPrivateUsage]
    assert len(run._resumes[sid]) == 1  # pyright: ignore[reportPrivateUsage]


def test_no_resume_if_the_transcript_goes_with_the_job(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    job(fake, sid[:8], sid, state="stopped")

    def rm(argv: list[str]) -> tuple[int, str]:
        for path in host.find_transcripts(sid):
            path.unlink()
        return 0, ""

    bg = Bg()
    run = runner(ctx, host, bg, Clock())
    run.run_rm = rm
    assert run.resume(sid, RESUME_WORKING) is False
    assert bg.calls == []
    assert "no transcript after claude rm" in caplog.text


def test_a_job_with_a_worktree_resumes_with_its_saved_options(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    # A job with a worktree resumes with no options, because options with its
    # record make a copy. Thus the launcher puts the model and the effort
    # level of the last turn into the saved options.
    last_turn = {
        **text_reply(),
        "requestedModel": "openai:gpt-6.1-sol",
        "effort": "low",
    }
    fake.write(host.find_transcripts(sid)[0], last_turn)
    channels = "--dangerously-load-development-channels"
    saved = [
        *("--name", "w", channels, "plugin:s@old", "plugin:n@m"),
        *("--effort", "high", "--model=opus", "--agent", "a"),
    ]
    path = job(
        fake,
        sid[:8],
        sid,
        state="stopped",
        worktreePath=str(tmp_path / "ws"),
        respawnFlags=saved,
    )
    # The launcher's own options replace the saved ones too, for example a
    # channel that changed since the job started.
    args = [channels, "plugin:s@new", "--agent", "a"]
    run = runner(ctx, host, Bg(), Clock(), claude_args=args)
    fake_jobs(fake, monkeypatch, run)
    calls: list[list[str]] = []
    bg, rm = run.run_claude, Rm(ctx)

    def counted(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        return bg(argv, cwd, timeout, env)

    run.run_claude, run.run_rm = counted, rm
    assert run.resume(sid, RESUME_WORKING) is True
    # `claude rm` can remove the worktree, so the job stays.
    assert rm.calls == []
    assert calls == [["claude", "--bg", "--resume", sid, RESUME_WORKING]]
    assert job_ids(fake) == {sid[:8]: sid}
    assert f"the job {sid[:8]} has a worktree" in caplog.text
    assert "copied" not in caplog.text
    record = json.loads(path.read_text())
    turn = ["--model", "openai:gpt-6.1-sol", "--effort", "low"]
    assert record["respawnFlags"] == ["--name", "w", *args, *turn]
    assert record["worktreePath"] == str(tmp_path / "ws")
    assert f"changed to {shlex.join([*args, *turn])}" in caplog.text


def moved_job(
    ctx: Context, fake: FakeClaude, tmp_path: Path, **extra: Any
) -> tuple[str, str, Path]:
    """A held session whose job, under the session's short id, continues
    another session, as after a `/clear` in the job. Return the session id,
    the id of the other session, and the job's state.json."""
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    other = fake.transcript(str(tmp_path / "ws"))
    fake.write(other, prompt("again"), text_reply())
    path = job(
        fake,
        sid[:8],
        sid,
        state="stopped",
        resumeSessionId=other.stem,
        linkScanPath=str(other),
        respawnFlags=["--model", "opus"],
        **extra,
    )
    return sid, other.stem, path


def test_a_job_that_continued_in_another_session_is_removed_before_the_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid, other, _ = moved_job(ctx, fake, tmp_path)
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    # The launcher removes the job first. Else Claude Code would wake it into
    # the other session.
    assert run.resume(sid, RESUME_WORKING) is True
    assert job_ids(fake) == {sid[:8]: sid}
    assert fake.adapter.job(sid[:8]) is not None
    assert fake.adapter.job(sid[:8]).resumes == sid  # pyright: ignore[reportOptionalMemberAccess]
    assert (
        f"removed the job {sid[:8]}, which continued the session {other}, before"
        " the resume"
    ) in caplog.text


def test_a_job_with_a_worktree_that_continued_in_another_session_blocks_the_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid, other, path = moved_job(ctx, fake, tmp_path, worktreePath=str(tmp_path))
    saved = path.read_text()
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    calls: list[list[str]] = []
    bg = run.run_claude

    def counted(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        return bg(argv, cwd, timeout, env)

    run.run_claude = counted
    assert run.resume(sid, RESUME_WORKING) is False
    assert run.resume(sid, RESUME_WORKING) is False
    # No `claude rm`, no wake into the other session, and the job's saved
    # options stay.
    assert calls == []
    assert path.read_text() == saved
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [
        (
            f"{sid}: not resumed: its job {sid[:8]} now continues the session"
            f" {other} and has a worktree, so a resume would open that session;"
            f" to resume this session, remove the job (claude rm {sid[:8]})"
        )
    ]


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_a_running_job_that_continued_in_another_session_blocks_the_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid, other, _ = moved_job(ctx, fake, tmp_path)
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    # The job's process registers under the session that it continues
    # (measured with Claude Code 2.1.301).
    stat = Path(f"/proc/{os.getpid()}/stat").read_text()
    start = stat[stat.rfind(")") + 2 :].split()[19]
    registry = fake.root / "sessions" / f"{os.getpid()}.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "procStart": start,
                "kind": "bg",
                "sessionId": other,
                "jobId": sid[:8],
            }
        )
    )
    assert run.resume(sid, RESUME_WORKING) is False
    # No `claude rm`, which would stop the job.
    assert fake.adapter.job(sid[:8]).resumes == other  # pyright: ignore[reportOptionalMemberAccess]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [
        (
            f"{sid}: not resumed: its job {sid[:8]} now continues the session"
            f" {other}, which runs; stop that job first"
        )
    ]
    # When the job stops, the launcher removes it and resumes the session.
    registry.unlink()
    assert run.resume(sid, RESUME_WORKING) is True
    assert job_ids(fake) == {sid[:8]: sid}
    assert fake.adapter.job(sid[:8]).resumes == sid  # pyright: ignore[reportOptionalMemberAccess]


def test_a_resume_back_into_the_jobs_worktree_is_not_a_move(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    launch = tmp_path / "ws"
    sid = held_session(ctx, fake, launch)
    worktree = launch / ".claude" / "worktrees" / "w"
    # The session last ran in the worktree of its job, from another
    # transcript path.
    record = ctx.state.session(HARNESS, sid)
    record.workspace, record.transcript = str(worktree), str(tmp_path / "old.jsonl")
    ctx.state.save_session(record)
    session = ctx.adapter.session_for_transcript(ctx.adapter.find_transcripts(sid)[0])
    assert session is not None

    def notice() -> str:
        return session_start_notice(
            ctx.state, ctx.adapter, session, "agent-1", str(launch), "resume"
        )

    # A job that owns no worktree: the hooks see a move.
    job(fake, sid[:8], sid, worktreePath=None)
    assert "resumed in a different place" in notice()
    # Claude Code starts the job in its first directory, then goes back to
    # the worktree.
    job(fake, sid[:8], sid, worktreePath=str(worktree))
    assert "different place" not in notice()
    job(fake, sid[:8], sid, worktreePath=str(worktree / "sub"))
    assert "resumed in a different place" in notice()
    # A worktree that the session entered by path: its job owns none, but
    # Claude Code goes back to it while it exists below the start directory.
    worktree.mkdir(parents=True)
    assert "different place" not in notice()
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    record.workspace = str(elsewhere)
    ctx.state.save_session(record)
    assert "resumed in a different place" in notice()


def test_saved_options_change_only_for_a_new_value(fake: FakeClaude) -> None:
    flags = ["--effort", "low", "--model", "sonnet"]
    path = job(fake, "j1", "s", respawnFlags=flags)
    before = path.stat().st_mtime_ns
    set_saved = fake.adapter.set_saved_options
    assert set_saved("j1", ["--model", "sonnet", "--effort", "low"]) is False
    assert set_saved("j1", []) is False
    assert path.stat().st_mtime_ns == before
    assert set_saved("j1", ["--effort", "high"]) is True
    assert json.loads(path.read_text())["respawnFlags"] == [
        "--model",
        "sonnet",
        "--effort",
        "high",
    ]
    # Saved options that are not a list of strings stay as they are.
    for odd in (None, "--model x", ["--model", 1]):
        job(fake, "j2", "s", respawnFlags=odd)
        assert set_saved("j2", ["--model", "haiku"]) is False
    assert set_saved("../j1", ["--model", "haiku"]) is False


def test_saved_options_keep_a_state_that_changed_after_the_read(
    fake: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = job(fake, "j1", "s", state="stopped", respawnFlags=["--model", "x"])
    read = claude_code_mod._read_state
    running = {"sessionId": "s", "state": "working", "respawnFlags": ["--model", "x"]}

    def read_then_start(p: Path) -> dict[str, Any] | None:
        # Claude Code starts the job between the read and the write.
        record = read(p)
        p.write_text(json.dumps(running))
        os.utime(p, ns=(1, 1))
        return record

    monkeypatch.setattr(claude_code_mod, "_read_state", read_then_start)
    assert fake.adapter.set_saved_options("j1", ["--model", "haiku"]) is False
    assert json.loads(path.read_text()) == running
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_a_job_with_a_worktree_that_fails_at_its_start_is_a_failed_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    path = job(fake, sid[:8], sid, state="stopped", worktreePath=str(tmp_path))
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    bg = run.run_claude

    def fails(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        result = bg(argv, cwd, timeout, env)
        state = json.loads(path.read_text())
        path.write_text(json.dumps({**state, "state": "failed", "detail": "exit 1"}))
        return result

    run.run_claude = fails
    assert run.resume(sid, RESUME_WORKING) is False
    assert f"the job {sid[:8]} failed at its start: exit 1" in caplog.text


def test_the_state_of_a_kept_job_from_before_the_resume_does_not_count(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    job(fake, sid[:8], sid, state="failed", detail="old", worktreePath=str(tmp_path))
    clock = Clock()
    # A `claude --bg` that does not change the job's state.
    run = runner(ctx, host, Bg(), clock)
    assert run.resume(sid, RESUME_WORKING) is True
    assert clock.t >= START_CHECK


def test_the_resume_logs_a_copy(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    monkeypatch.setenv("FAKE_CLAUDE_COPY", "1")
    assert run.resume(sid, RESUME_WORKING) is True
    (copy,) = job_ids(fake).values()
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [
        f"{sid}: the resume copied the session under the new id {copy[:8]}",
        (
            f"{sid}: claude --bg: note: session {sid[:8]} is already running in the"
            f" background, so this started a copy as {copy[:8]}."
        ),
    ]
    # No more resumes: each would start another copy.
    calls = len(job_ids(fake))
    assert run.resume(sid, RESUME_WORKING) is False
    assert run.resume(sid, RESUME_WORKING) is False
    assert len(job_ids(fake)) == calls
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors[2:] == [
        (
            f"{sid}: not resumed: an earlier resume copied it as {copy[:8]}; stop"
            " the copies, then resume it by hand"
        )
    ]
    # Once the session runs again, the launcher can resume it later.
    run.resume_needed([sid])
    assert ctx.state.get(f"resume_copied:claude-code:{sid}") is None


def registration(
    fake: FakeClaude, pid: int, sid: str, domain: str | None, kind: str = "bg"
) -> Path:
    """Write a live-session registry record of Claude Code."""
    record: dict[str, Any] = {"pid": pid, "kind": kind, "sessionId": sid}
    if domain is not None:
        record["pidDomain"] = domain
    path = fake.root / "sessions" / f"{pid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))
    return path


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"tool_name": "CronCreate", "tool_response": {"id": "7aaf9d08"}},
            TimerChange("cron:7aaf9d08", add=True),
        ),
        (
            {
                "tool_name": "CronCreate",
                "tool_response": "Scheduled recurring job 7aaf9d08 (17,47 * * * *).",
            },
            TimerChange("cron:7aaf9d08", add=True),
        ),
        (
            {"tool_name": "CronCreate", "tool_use_id": "toolu_1"},
            TimerChange("cron:?toolu_1", add=True),
        ),
        (
            {"tool_name": "CronDelete", "tool_input": {"id": "7aaf9d08"}},
            TimerChange("cron:7aaf9d08", add=False),
        ),
        ({"tool_name": "CronDelete", "tool_input": {}}, None),
        (
            {"tool_name": "ScheduleWakeup", "tool_input": {"delaySeconds": 1}},
            TimerChange("wakeup", add=True, until=1000.0 + 60 + 300),
        ),
        (
            {"tool_name": "ScheduleWakeup", "tool_input": {"delaySeconds": 1200}},
            TimerChange("wakeup", add=True, until=1000.0 + 1200 + 300),
        ),
        (
            {"tool_name": "ScheduleWakeup", "tool_input": {}},
            TimerChange("wakeup", add=True, until=1000.0 + 3600 + 300),
        ),
        (
            {"tool_name": "ScheduleWakeup", "tool_input": {"stop": True}},
            TimerChange("wakeup", add=False),
        ),
        # The payloads that Claude Code 2.1.301 gave.
        (
            {
                "tool_name": "CronCreate",
                "tool_input": {
                    "cron": "*/30 * * * *",
                    "prompt": "say recurring fired",
                    "recurring": True,
                },
                "tool_response": {
                    "id": "2aab2397",
                    "humanSchedule": "Every 30 minutes",
                    "recurring": True,
                    "durable": False,
                    "nextFireAt": 1796029350006.4868,
                },
            },
            TimerChange("cron:2aab2397", add=True),
        ),
        (
            {
                "tool_name": "CronCreate",
                "tool_input": {
                    "cron": "52 3 30 11 *",
                    "prompt": "say one-shot fired",
                    "recurring": False,
                },
                "tool_response": {
                    "id": "124f27a9",
                    "humanSchedule": "52 3 30 11 *",
                    "recurring": False,
                    "durable": False,
                    "nextFireAt": 1796028720000,
                },
            },
            TimerChange("cron:124f27a9", add=True, until=1796028720.0 + 300),
        ),
        (
            {
                "tool_name": "CronCreate",
                "tool_input": {"cron": "52 3 30 11 *", "recurring": False},
                "tool_response": {"id": "124f27a9"},
            },
            TimerChange("cron:124f27a9", add=True),
        ),
        (
            {
                "tool_name": "CronDelete",
                "tool_input": {"id": "2aab2397"},
                "tool_response": {"id": "2aab2397"},
            },
            TimerChange("cron:2aab2397", add=False),
        ),
        (
            {
                "tool_name": "ScheduleWakeup",
                "tool_input": {
                    "delaySeconds": 5000,
                    "reason": "a wakeup",
                    "prompt": "/loop tick",
                    "noop": False,
                },
                "tool_response": {
                    "scheduledFor": 1796032620000,
                    "clampedDelaySeconds": 3600,
                    "wasClamped": True,
                },
            },
            TimerChange("wakeup", add=True, until=1796032620.0 + 300),
        ),
        (
            {
                "tool_name": "ScheduleWakeup",
                "tool_input": {"stop": True},
                "tool_response": {
                    "scheduledFor": 0,
                    "clampedDelaySeconds": 0,
                    "wasClamped": False,
                    "stopped": True,
                    "cancelledWakeups": 1,
                },
            },
            TimerChange("wakeup", add=False),
        ),
        ({"tool_name": "CronList"}, None),
        ({"tool_name": "Bash"}, None),
    ],
)
def test_timer_change(payload: dict[str, Any], expected: TimerChange | None) -> None:
    assert timer_change(payload, 1000.0) == expected


TIMERS = ["cron:2aab2397", "cron:124f27a9", "cron:?toolu_1", "wakeup"]


@pytest.mark.parametrize(
    ("crons", "stale"),
    [
        # The crons of a Stop payload of Claude Code 2.1.301. The second is
        # a wakeup.
        (
            [
                {
                    "id": "2aab2397",
                    "schedule": "*/30 * * * *",
                    "recurring": True,
                    "prompt": "say recurring fired",
                },
                {
                    "id": "82caf388",
                    "schedule": "54 3 * * *",
                    "recurring": False,
                    "prompt": "/loop tick",
                },
            ],
            ["cron:124f27a9"],
        ),
        ([], TIMERS),
        ([{"cron": "x"}], []),
        (None, []),
    ],
)
def test_stale_timers(crons: list[dict[str, Any]] | None, stale: list[str]) -> None:
    payload: dict[str, Any] = {"hook_event_name": "Stop"}
    if crons is not None:
        payload["session_crons"] = crons
    assert stale_timers(payload, TIMERS) == stale


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_attached_finds_a_claude_attach_process(tmp_path: Path) -> None:
    adapter = ClaudeCode(tmp_path / "claude")
    name = f"zz{uuid.uuid4().hex[:12]}"
    assert not adapter.attached({name})
    script = "import sys, time; sys.stdout.write('up\\n'); sys.stdout.flush(); time.sleep(60)"
    proc = subprocess.Popen(
        [sys.executable, "-c", script, "attach", name], stdout=subprocess.PIPE
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline() == b"up\n"
        assert adapter.attached({name, "other"})
        assert not adapter.attached({"other"})
    finally:
        proc.kill()
        proc.wait()


def fake_ps(
    monkeypatch: pytest.MonkeyPatch, outputs: Mapping[str, str | None]
) -> list[list[str]]:
    """Make the adapter run as on macOS. The fake `ps` returns the output for
    its arguments (joined with spaces), or fails for None. Return the
    argument lists of the calls."""
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "ps"
        assert kwargs["env"]["LC_ALL"] == "C" and kwargs["env"]["TZ"] == "UTC"
        calls.append(argv[1:])
        out = outputs[" ".join(argv[1:])]
        if out is None:
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(claude_code_mod.sys, "platform", "darwin")
    monkeypatch.setattr(claude_code_mod.subprocess, "run", run)
    return calls


def test_attached_reads_ps_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = ClaudeCode(tmp_path / "claude")
    listing = (
        "/sbin/launchd\n"
        "/usr/local/bin/node /opt/claude/cli.js attach aa11\n"
        "-zsh\n"
        "vim attach\n"
    )
    calls = fake_ps(monkeypatch, {"-axww -o args=": listing})
    assert adapter.attached({"aa11", "other"})
    assert not adapter.attached({"other"})
    assert not adapter.attached({"vim"})
    assert calls == [["-axww", "-o", "args="]] * 3
    fake_ps(monkeypatch, {"-axww -o args=": None})
    assert adapter.attached({"other"})


def test_alive_compares_the_ps_start_time_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = claude_code_mod._alive  # pyright: ignore[reportPrivateUsage]
    pid = os.getpid()
    lstart = f"-o lstart= -p {pid}"
    start = "Tue Dec  1 10:00:00 2026"
    fake_ps(monkeypatch, {lstart: start + "\n"})
    record = {"pid": pid, "procStart": start}
    assert alive(record, proven=True)
    # A reused pid: the process started after the record.
    assert not alive({"pid": pid, "procStart": "Mon Nov 30 09:00:00 2026"}, proven=True)
    assert not alive({"pid": pid}, proven=True)
    fake_ps(monkeypatch, {lstart: None})
    assert not alive(record, proven=True)
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    calls = fake_ps(monkeypatch, {})
    assert not alive({"pid": dead.pid, "procStart": start}, proven=True)
    assert not alive({"pid": dead.pid, "procStart": start})
    assert calls == []
    # Without `proven`, a reused pid does not count, but a record with no
    # start time does.
    fake_ps(monkeypatch, {lstart: start + "\n"})
    assert alive(record)
    assert alive({"pid": pid})
    assert not alive({"pid": pid, "procStart": "Mon Nov 30 09:00:00 2026"})
    # If the comparison is not certain, a live pid counts, so that it blocks a
    # destructive move.
    assert alive({"pid": pid, "procStart": "2026-11-30T09:00:00Z"})
    fake_ps(monkeypatch, {lstart: None})
    assert alive({"pid": pid, "procStart": "Mon Nov 30 09:00:00 2026"})

    sid = str(uuid.uuid4())
    sessions = tmp_path / "claude" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "procStart": start,
                "kind": "bg",
                "sessionId": sid,
                "jobId": "aa11",
                "status": "idle",
                "statusUpdatedAt": 1_793_954_905_482,
            }
        )
    )
    fake_ps(monkeypatch, {lstart: start + "\n"})
    adapter = ClaudeCode(tmp_path / "claude")
    assert adapter.idle_since(sid) == ("aa11", 1_793_954_905.482)


def test_ancestors_reads_the_parent_chain_from_ps_on_macos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ancestors = claude_code_mod._ancestors  # pyright: ignore[reportPrivateUsage]
    me, parent = os.getpid(), os.getppid()
    listing = (
        f"    1     0\n"
        f"  {parent}  4242\n"
        f" 4242   777\n"
        f"  777     1\n"
        f" 5555  4242\n"
        f"  {me}  {parent}\n"
        "garbage\n"
    )
    calls = fake_ps(monkeypatch, {"-ax -o pid=,ppid=": listing})
    assert ancestors() == {me, parent, 4242, 777, 1}
    assert calls == [["-ax", "-o", "pid=,ppid="]]
    # A loop in the listing ends the walk.
    fake_ps(monkeypatch, {"-ax -o pid=,ppid=": f"{parent} 4242\n4242 {parent}\n"})
    assert ancestors() == {me, parent, 4242}
    # If `ps` fails, only this process and its parent.
    fake_ps(monkeypatch, {"-ax -o pid=,ppid=": None})
    assert ancestors() == {me, parent}


def test_current_job_finds_the_record_of_a_grandparent_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = str(uuid.uuid4())
    config = tmp_path / "claude"
    (config / "sessions").mkdir(parents=True)
    (config / "jobs" / "aa11").mkdir(parents=True)
    state = {"sessionId": sid, "state": "running"}
    (config / "jobs" / "aa11" / "state.json").write_text(json.dumps(state))
    monkeypatch.setenv("CLAUDE_JOB_DIR", str(config / "jobs" / "aa11"))
    start = "Tue Dec  1 10:00:00 2026"
    # A live process that the fake `ps` gives as the parent of our parent.
    job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (config / "sessions" / f"{job.pid}.json").write_text(
            json.dumps(
                {"pid": job.pid, "procStart": start, "kind": "bg", "jobId": "aa11"}
            )
        )
        tree = f"{os.getpid()} {os.getppid()}\n{os.getppid()} {job.pid}\n{job.pid} 1\n"
        lstart = f"-o lstart= -p {job.pid}"
        fake_ps(monkeypatch, {"-ax -o pid=,ppid=": tree, lstart: start + "\n"})
        assert ClaudeCode(config).current_job() == state
        # The process is not an ancestor.
        fake_ps(
            monkeypatch,
            {"-ax -o pid=,ppid=": f"{os.getppid()} 1\n", lstart: start + "\n"},
        )
        assert ClaudeCode(config).current_job() is None
    finally:
        job.kill()
        job.wait()


def test_idle_since_reads_the_idle_or_waiting_bg_record_of_a_live_process(
    fake: FakeClaude,
) -> None:
    sid, other = str(uuid.uuid4()), str(uuid.uuid4())
    stat = Path("/proc/self/stat").read_text()
    start = stat[stat.rfind(")") + 2 :].split()[19]
    sessions = fake.root / "sessions"
    sessions.mkdir(parents=True)

    def write(pid: int, **fields: Any) -> None:
        record = {
            "pid": pid,
            "procStart": start,
            "kind": "bg",
            "sessionId": sid,
            "jobId": "aa11",
            "status": "idle",
            "statusUpdatedAt": 1_793_954_905_482,
            **fields,
        }
        (sessions / f"{pid}.json").write_text(json.dumps(record))

    adapter = ClaudeCode(fake.root)
    write(os.getpid())
    assert adapter.idle_since(sid) == ("aa11", 1_793_954_905.482)
    assert adapter.idle_since(other) is None
    # An open question or permission prompt: the wait starts the idle time.
    write(os.getpid(), status="waiting", waitingFor="input needed")
    assert adapter.idle_since(sid) == ("aa11", 1_793_954_905.482)
    for fields in (
        {"status": "busy"},
        {"status": "shell"},
        {"kind": "interactive"},
        {"procStart": "1"},
        {"jobId": "-x"},
        {"statusUpdatedAt": "soon"},
    ):
        write(os.getpid(), **fields)
        assert adapter.idle_since(sid) is None, fields


def test_foreign_registrations_are_bg_records_from_another_pid_domain(
    fake: FakeClaude,
) -> None:
    sid, other = str(uuid.uuid4()), str(uuid.uuid4())
    here = claude_code_mod._pid_domain()  # pyright: ignore[reportPrivateUsage]
    foreign = registration(fake, 261, sid, "linux::pid:[6]")
    registration(fake, 262, sid, "linux::pid:[6]", kind="interactive")
    registration(fake, 263, sid, here)
    registration(fake, 264, sid, None)
    registration(fake, 265, other, "linux::pid:[6]")
    assert ClaudeCode(fake.root).foreign_registrations(sid) == [foreign]


def test_the_pid_domain_on_macos_is_darwin(
    fake: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code 2.1.301 records this value on macOS.
    monkeypatch.setattr(claude_code_mod.sys, "platform", "darwin")
    sid = str(uuid.uuid4())
    registration(fake, 261, sid, "darwin")
    foreign = registration(fake, 262, sid, "linux::pid:[6]")
    assert ClaudeCode(fake.root).foreign_registrations(sid) == [foreign]


def test_the_resume_skips_a_session_registered_in_another_pid_namespace(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    # From the process of an earlier container: Claude Code would copy it.
    stale = registration(fake, 261, sid, "linux::pid:[6]")
    assert run.resume(sid, RESUME_WORKING) is False
    assert run.resume(sid, RESUME_WORKING) is False
    assert job_ids(fake) == {}
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [
        (
            f"{sid}: not resumed: Claude Code counts it as running in another"
            f" pid domain ({stale}); if no process there runs it, remove these"
            " files"
        )
    ]
    stale.unlink()
    assert run.resume(sid, RESUME_WORKING) is True
    assert list(job_ids(fake).values()) == [sid]


def test_the_resume_skips_a_session_with_an_unreadable_job_state(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    # A write that a crash stopped: the launcher cannot remove the job, and
    # Claude Code would copy the session.
    job = fake.root / "jobs" / sid[:8]
    job.mkdir(parents=True)
    state = job / "state.json"
    state.write_bytes(b"\0" * 64)
    assert run.resume(sid, RESUME_WORKING) is False
    assert run.resume(sid, RESUME_WORKING) is False
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [
        (
            f"{sid}: not resumed: the job state {state} has no valid session id,"
            " so a resume would start a copy; if no process runs the job, remove"
            " its directory"
        )
    ]
    state.unlink()
    job.rmdir()
    assert run.resume(sid, RESUME_WORKING) is True
    assert list(job_ids(fake).values()) == [sid]


def test_the_resume_finds_a_copy_from_the_job_state(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    copy = str(uuid.uuid4())
    run = runner(ctx, host, Bg(), Clock())
    # No note in the output: the state of the new job has the copy's id.
    run.run_claude = job_bg(
        fake, monkeypatch, {"sessionId": copy, "state": "working", "detail": "x"}
    )
    assert run.resume(sid, RESUME_WORKING) is True
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [f"{sid}: the resume copied the session under the new id {copy}"]


def test_resume_needs_a_local_copy_and_workspace(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    ws = tmp_path / "ws"
    sid = held_session(ctx, fake, ws)
    set_status(ctx, sid, "working")
    bg = Bg()
    run = runner(ctx, host, bg, Clock())
    ws.rmdir()
    run.tick()
    assert bg.calls == []
    ws.mkdir()
    for path in host.find_transcripts(sid):
        path.unlink()
    run.tick()
    assert bg.calls == []


def test_boot_restores_held_sessions(
    ctx: Context, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def restore_held(c: Context, adapter: ClaudeCode, workspace: str) -> HeldRestore:
        calls.append(workspace)
        return HeldRestore(0, [])

    monkeypatch.setattr("hyperspace_client.drivers.restore_held", restore_held)
    runner(ctx, host, Bg(), Clock(), workspace="/w").run(max_ticks=3)
    launcher(ctx, host, Rm(ctx), Clock()).run(max_ticks=1)
    assert calls == ["/w"]


def fresh_runner(
    ctx: Context, tmp_path: Path, bg: Bg, clock: Clock
) -> tuple[Launcher, Host]:
    """A runner on the same host whose config and state directories are new
    and empty, as after a pod restart."""
    fresh = Host(tmp_path / "claude-2")
    c = Context(
        api=ctx.api, state=State(tmp_path / "state-2"), adapter=fresh, host=ctx.host
    )
    return runner(c, fresh, bg, clock), fresh


@pytest.mark.parametrize("failure", ["list", "session"])
def test_failed_boot_restore_is_retried(
    ctx: Context,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    bg = Bg()
    clock = Clock()
    run, fresh = fresh_runner(ctx, tmp_path, bg, clock)
    api = run.ctx.api
    session_page, manifest = api.session_page, api.manifest
    fails = [1]

    def flaky_sessions(**filters: Any) -> Any:
        # Only the list of `restore_held`, which has no `open` filter.
        if failure == "list" and "open" not in filters and fails:
            fails.pop()
            raise httpx.ConnectError("server not available")
        return session_page(**filters)

    def flaky_manifest(*args: Any) -> Any:
        if failure == "session" and fails:
            fails.pop()
            raise ApiError(503, "unavailable")
        return manifest(*args)

    monkeypatch.setattr(api, "session_page", flaky_sessions)
    monkeypatch.setattr(api, "manifest", flaky_manifest)
    run.run(max_ticks=1)
    assert not fails
    assert fresh.find_transcripts(sid) == []
    assert bg.calls == []
    # The server is available again. A later tick restores and resumes the
    # session, with no restart of the launcher.
    run.tick()
    assert fresh.find_transcripts(sid) == [
        fresh.project_dir(str(tmp_path / "ws")) / f"{sid}.jsonl"
    ]
    assert [(argv[5], cwd) for argv, cwd in bg.calls] == [(sid, str(tmp_path / "ws"))]
    run.ctx.state.close()


def test_restore_retry_backs_off(
    ctx: Context, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []
    clock = Clock()

    def restore_held(c: Context, adapter: ClaudeCode, workspace: str) -> HeldRestore:
        calls.append(clock.t)
        if len(calls) < 4:
            return HeldRestore(0, ["s1"])
        return HeldRestore(1, [])

    monkeypatch.setattr("hyperspace_client.drivers.restore_held", restore_held)
    run = runner(ctx, host, Bg(), clock)
    run.run(max_ticks=20)
    # One tick each 60 s; the waits are 60, 120 and 240 s, then no more
    # restores after one with no failure.
    assert calls == [0, 60, 180, 420]


def test_launcher_claude_args_config(tmp_path: Path) -> None:
    none = tmp_path / "none.toml"
    env = {
        "HYPERSPACE_LAUNCHER_CLAUDE_ARGS": '["--agent", "opus", "--permission-mode", "default"]'
    }
    assert claude_code(load(env, none))["args"] == [
        "--agent",
        "opus",
        "--permission-mode",
        "default",
    ]
    assert claude_code(load({}, none))["args"] == []
    toml = tmp_path / "config.toml"
    toml.write_text('launcher_claude_args = ["--agent", "sonnet"]\n')
    assert claude_code(load({}, toml))["args"] == ["--agent", "sonnet"]
    for bad in (
        "not json",
        '"--agent"',
        "[1]",
        '[""]',
        '["--resume", "x"]',
        '["--resume=x"]',
        '["--fork-session"]',
        '["-p"]',
        '["--bg"]',
        '["--", "x"]',
        '["-pc"]',
        '["-rabc"]',
        '["-p=x"]',
    ):
        with pytest.raises(ConfigError):
            claude_code(load({"HYPERSPACE_LAUNCHER_CLAUDE_ARGS": bad}, none))


@pytest.mark.parametrize(
    "args",
    [
        ["--dangerously-load-development-channels", "plugin:a@b"],
        ["--agent", "opus", "--add-dir", "/a", "/b"],
        ["--allowedTools", "Bash"],
        ["--allowed-tools", "Bash"],
        ["--disallowedTools", "Bash"],
        ["--disallowed-tools", "Bash"],
        ["--betas", "x"],
        ["--channels", "plugin:a@b"],
        ["--file", "spec"],
        ["--mcp-config", "a.json"],
        ["--tools", "Bash"],
        ["--plugin-dir", "/opt/plugins"],
        ["--agent", "opus", "--plugin-dir=/opt/plugins"],
        # With no value, the option takes the message.
        ["--agent", "opus", "--tools"],
        # The `=` form also takes the arguments after it.
        ["--agent", "opus", "--add-dir=/a"],
        ["--agent", "opus", "--add-dir=/a", "/b"],
        ["--dangerously-load-development-channels=plugin:a@b"],
    ],
)
def test_launcher_claude_args_cannot_end_with_a_list_option(args: list[str]) -> None:
    last = [a for a in args if a.startswith("-")][-1].split("=", 1)[0]
    with pytest.raises(ConfigError, match="put an option that") as exc:
        check_claude_args(args)
    assert f"cannot be {last}," in str(exc.value)


@pytest.mark.parametrize(
    "args",
    [
        [
            "--dangerously-load-development-channels",
            "plugin:a@b",
            "--dangerously-skip-permissions",
        ],
        ["--add-dir", "/a", "/b", "--agent", "opus"],
        ["--add-dir=/a", "--agent", "opus"],
        ["--agent", "opus"],
        ["--dangerously-skip-permissions"],
        [],
    ],
)
def test_launcher_claude_args_can_end_with_other_options(args: list[str]) -> None:
    assert check_claude_args(args) == args


def test_pending_restore_blocks_the_resume(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    sid = held_session(ctx, fake, ws)
    set_status(ctx, sid, "working")
    teleport = ctx.api.teleport

    def lost(*args: Any) -> Any:
        raise httpx.ReadTimeout("timeout")

    # A restore writes the files, but cannot confirm its teleport request.
    monkeypatch.setattr(ctx.api, "teleport", lost)
    with pytest.raises(TeleportError, match="confirmation"):
        restore(ctx, host, sid, str(ws))
    assert ctx.state.get(f"restore_pending:{HARNESS}:{sid}")
    assert host.find_transcripts(sid)
    bg = Bg()
    clock = Clock()
    run = runner(ctx, host, bg, clock)
    # The restore retry fails again. The runner does not resume.
    run.tick()
    assert ctx.state.get(f"restore_pending:{HARNESS}:{sid}")
    assert bg.calls == []
    # The restore retry confirms the restore. The runner resumes.
    monkeypatch.setattr(ctx.api, "teleport", teleport)
    clock.t += 60
    run.tick()
    assert not ctx.state.get(f"restore_pending:{HARNESS}:{sid}")
    assert [(argv[5], cwd) for argv, cwd in bg.calls] == [(sid, str(ws))]


def test_no_resume_while_another_process_holds_the_session_lock(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    bg = Bg()
    run = runner(ctx, host, bg, Clock())
    # For example, a restore or a sync of the session.
    other = State(tmp_path / "state")
    try:
        with other.try_lock(HARNESS, sid) as locked:
            assert locked
            run.tick()
            assert bg.calls == []
    finally:
        other.close()
    run.tick()
    assert [argv[5] for argv, _ in bg.calls] == [sid]


def test_resume_holds_the_session_lock_only_through_the_launch(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "working")
    pidfile = tmp_path / "daemon.pid"
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "daemon")
    monkeypatch.setenv("FAKE_CLAUDE_PIDFILE", str(pidfile))
    held: list[bool] = []

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        with ctx.state.try_lock(HARNESS, sid) as free:
            held.append(not free)
        # The fake starts a daemon that continues to run, as `claude --bg` can.
        return run_bg([sys.executable, FAKE, *argv[1:]], cwd, timeout, env)

    run = runner(ctx, host, Bg(), Clock())
    run.run_claude = bg
    run.tick()
    daemon = int(pidfile.read_text())
    try:
        assert held == [True]
        # The daemon must not keep the lock, because the hooks of the session
        # need it.
        with ctx.state.try_lock(HARNESS, sid) as free:
            assert free
        os.kill(daemon, 0)
    finally:
        os.kill(daemon, signal.SIGKILL)


@pytest.mark.parametrize(
    "outcome",
    [
        RunResult(0, ""),
        RunResult(1, "error"),
        # `claude --bg` timed out.
        RunResult(None, ""),
        OSError("claude: not found"),
    ],
)
def test_a_checkpoint_that_the_launch_blocks_runs_after_it(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    outcome: RunResult | OSError,
) -> None:
    # The CLI and the launcher use the same state directory and server.
    for name, value in {
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "HYPERSPACE_CONFIG": str(tmp_path / "none.toml"),
        "HYPERSPACE_URL": "http://127.0.0.1:9",
        "HYPERSPACE_TOKEN": "unused",
        "HYPERSPACE_HOST": "laptop",
        "CLAUDE_CONFIG_DIR": str(fake.root),
    }.items():
        monkeypatch.setenv(name, value)

    def context(cfg: Config, state: State) -> Context:
        return Context(
            api=server.api("laptop"), state=state, adapter=ClaudeCode(), host=cfg.host
        )

    monkeypatch.setattr("hyperspace_client.cli._context", context)
    host = Host(fake.root)
    ctx = Context(
        api=server.api("laptop"),
        state=State(tmp_path / "xdg" / "hyperspace"),
        adapter=host,
        host="laptop",
    )
    try:
        ws = tmp_path / "ws"
        sid = held_session(ctx, fake, ws)
        set_status(ctx, sid, "working")
        transcript = host.find_transcripts(sid)[0]
        cfg = load()
        hooked: list[list[str]] = []

        def checkpoint(args: list[str]) -> None:
            hooked.append(args)
            assert main(args) == 0

        def bg(
            argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
        ) -> RunResult:
            # Before `claude --bg` returns (or times out), the session runs a
            # short turn. Its Stop hook starts a checkpoint, which does not
            # get the session's lock.
            fake.write(transcript, prompt("go on"), text_reply())
            handle(
                {
                    "hook_event_name": "Stop",
                    "transcript_path": str(transcript),
                    "cwd": str(ws),
                },
                cfg,
                start=checkpoint,
            )
            assert hooked
            assert ctx.state.dirty_since(HARNESS, sid) is not None
            if isinstance(outcome, OSError):
                raise outcome
            return outcome

        started: list[list[str]] = []
        run = runner(ctx, host, Bg(), Clock(), start=started.append)
        run.run_claude = bg
        run.tick()
        assert started == [
            ["--quiet", "sync", "--checkpoint", "--transcript", str(transcript)]
        ]
        assert main(started[0]) == 0
        assert ctx.state.dirty_since(HARNESS, sid) is None
        assert state(ctx, sid).get("status", {}).get("status") == "ready"
        files = server.store.manifest(SessionKey("default", HARNESS, sid))["files"]
        lengths = [
            g["length"]
            for f in files
            if f["kind"] == "log"
            for g in f["generations"]
            if g["id"] == f["active"]
        ]
        assert transcript.stat().st_size in lengths
    finally:
        ctx.state.close()


@pytest.mark.parametrize("status", [None, "ready", "waiting", "working"])
def test_runner_resumes_pending_wake(
    ctx: Context,
    server: Server,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    status: str | None,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "workspace")
    if status == "ready":
        set_status(ctx, sid, status, reason="idle")
    elif status == "waiting":
        set_status(ctx, sid, status, wake="message")
    elif status is not None:
        set_status(ctx, sid, status)
    sender = server.api("sender")
    assert sender.wake(HARNESS, {"session": sid})["verdict"] == "queued"
    bg, clock = Bg(), Clock()
    run = runner(ctx, host, bg, clock)
    run.tick()
    assert sender.wake(HARNESS, {"session": sid})["verdict"] == "waking"
    expected = (
        f"{RESUME_WORKING}\n{RESUME_WAKE}" if status == "working" else RESUME_WAKE
    )
    assert [argv[-1] for argv, _ in bg.calls] == [expected]
    assert state(ctx, sid).get("wake_request") is not None
    host.live = [sid]
    run.tick()
    assert "wake_request" not in state(ctx, sid)
    assert len(bg.calls) == 1
    sender.close()


def test_a_scheduled_wake_resumes_a_done_session(
    ctx: Context,
    server: Server,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "workspace")
    set_status(ctx, sid, "done", source_kind="agent")
    # The body that subspace sends when a wake of the session comes due: the
    # session reopens itself for its own wake.
    body = {
        "event": "wake",
        "session": sid,
        "handle": "",
        "harness": HARNESS,
        "pending": 1,
        "items": [{"kind": "wake", "id": "w1", "due_at": 1766000000.0}],
        "reopen": {"reason": "scheduled wake w1", "by": sid},
    }
    subspace = server.api("subspace")
    assert subspace.wake(HARNESS, body)["verdict"] == "queued"
    status = state(ctx, sid).get("status")
    assert status is not None
    assert (status["status"], status.get("note")) == (
        "ready",
        "reopened: scheduled wake w1",
    )
    bg, clock = Bg(), Clock()
    launcher(ctx, host, Rm(ctx), clock, run_claude=bg).tick()
    assert [argv[-1] for argv, _ in bg.calls] == [RESUME_WAKE]
    subspace.close()


@pytest.mark.parametrize("stay", [False, True])
def test_each_launcher_acts_on_wakes(
    ctx: Context,
    server: Server,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    stay: bool,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "workspace")
    set_status(ctx, sid, "working")
    bg, clock = Bg(), Clock()
    run = launcher(ctx, host, Rm(ctx), clock, stay=stay, run_claude=bg)
    requests: list[httpx.Request] = []
    server.clients[0].event_hooks["request"].append(requests.append)
    run.tick()
    assert not bg.calls
    heartbeats = [
        json.loads(r.content) for r in requests if r.url.path.endswith("heartbeat")
    ]
    assert heartbeats[-1].get("wakes") is True
    assert bool(heartbeats[-1].get("launches")) == stay
    host.live = [sid]
    run.tick()
    sender = server.api("sender")
    assert sender.wake(HARNESS, {"session": sid})["verdict"] == "live"
    run.tick()
    assert not bg.calls
    host.live = []
    run.tick()
    assert [argv[-1] for argv, _ in bg.calls] == [RESUME_WAKE]
    sender.close()


def test_ls_shows_pending_wake(
    ctx: Context,
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sid = held_session(ctx, fake, tmp_path / "workspace")
    sender = server.api("sender")
    sender.wake(HARNESS, {"session": sid, "pending": 2})
    _print_status_table(ctx.api.sessions(), 3600)
    assert "wake pending" in capsys.readouterr().out
    assert [s["session_id"] for s in ctx.api.all_sessions(wake="pending")] == [sid]
    sender.close()


@pytest.mark.parametrize("runner_mode", [False, True])
def test_done_session_is_not_resumed_for_a_wake(runner_mode: bool) -> None:
    summary = _summary({"status": "done"})
    summary["state"]["wake_request"] = {"received": "t", "count": 1}
    assert needs_process(summary, "agent-1", False, runner_mode) is None


def test_workstation_without_wake_capability(
    ctx: Context,
    server: Server,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
) -> None:
    sid = held_session(ctx, fake, tmp_path / "workspace")
    sender = server.api("sender")
    sender.wake(HARNESS, {"session": sid})
    ctx.api._capabilities = {"liveness"}  # pyright: ignore[reportPrivateUsage]
    bg, clock = Bg(), Clock()
    run = launcher(ctx, host, Rm(ctx), clock, stay=True, run_claude=bg)
    run.tick()
    assert not bg.calls
    assert sender.wake(HARNESS, {"session": sid})["verdict"] == "queued"
    sender.close()


@pytest.mark.parametrize(
    "mode", ["started", "error", "missing", "cwd", "workspace", "off"]
)
def test_launch_pass(
    ctx: Context, host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:

    register_host(ctx)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sid = str(uuid.uuid4())
    item = ctx.api.launch(
        HARNESS,
        {
            "host": ctx.host,
            "prompt": "--dangerously-skip-permissions",
            "workspace": str(workspace),
        },
    )
    calls: list[list[str]] = []

    def start(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        assert argv[-3:] == ["--bg", "--", "--dangerously-skip-permissions"]
        assert "HYPERSPACE_LAUNCH" not in env
        marker = json.loads(argv[argv.index("--settings") + 1])["env"]
        assert marker["HYPERSPACE_LAUNCH"] == item["launch"]
        assert "HYPERSPACE_LAUNCH_PARENT" not in env
        if mode == "error":
            return RunResult(1, "start failed\nmore detail")
        if mode != "missing":
            path = host.config_dir / "jobs" / "job1" / "state.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {"sessionId": sid, "cwd": "/wrong" if mode == "cwd" else cwd}
                )
            )
        return RunResult(0, "backgrounded · job1")

    if mode == "workspace":
        workspace.rmdir()
    run = Launcher(
        ctx,
        host,
        FAKE,
        60,
        None,
        workspace=str(workspace),
        run_claude=start,
        launches=mode != "off",
    )
    run.launch_pending()
    run.launch_pending()
    result = ctx.api.get_launch(HARNESS, item["launch"])
    expected = {
        "started": "started",
        "error": "failed",
        "missing": "claimed",
        "cwd": "claimed",
        "workspace": "failed",
        "off": "pending",
    }
    assert result["state"] == expected[mode]
    assert len(calls) == (0 if mode in ("workspace", "off") else 1)
    if mode == "started":
        assert result["session"] == sid
        assert (
            ctx.state.session(HARNESS, sid).metadata["links"]["launch"]
            == item["launch"]
        )
        assert launch_session(host.config_dir, "../job1", str(workspace)) is None
    assert launch_job_id("backgrounded · job1") == "job1"
    assert launch_job_id("job started") is None


@pytest.mark.parametrize("option", ["--name"])
def test_launch_options_owned(option: str) -> None:
    with pytest.raises(ConfigError):
        check_claude_args([option, "value"])


def test_launch_argv_values() -> None:

    item = cast(
        Launch,
        {
            "prompt": "--dangerously-skip-permissions",
            "model": "--bad",
            "effort": "high",
            "name": "a b",
        },
    )
    assert launch_argv(FAKE, [], item) == [
        FAKE,
        "--model=--bad",
        "--effort=high",
        "--name=a b",
        "--bg",
        "--",
        "--dangerously-skip-permissions",
    ]


def test_an_idle_launch_argv_has_no_prompt() -> None:
    item = cast(Launch, {"prompt": "ignored", "model": "haiku"})
    assert launch_argv(FAKE, [], item, idle=True) == [FAKE, "--model=haiku", "--bg"]


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact"])
def test_launch_hook_marker(source: str) -> None:
    env = {
        "HYPERSPACE_LAUNCH": "l_one",
        "HYPERSPACE_LAUNCH_PARENT": "parent",
        "HYPERSPACE_LAUNCH_ORIGIN": "origin",
        "CLAUDE_JOB_DIR": "/jobs/12345678",
    }
    assert ClaudeCode.launch_marker(source, env, "12345678-session") == (
        ("l_one", "parent", "origin") if source == "startup" else None
    )


@pytest.mark.parametrize("link", ["parent", "origin"])
def test_launch_hook_sync_links(
    ctx: Context, fake: FakeClaude, host: Host, link: str
) -> None:

    register_host(ctx)
    parent = session(ctx, fake)
    response = ctx.api.launch(HARNESS, {"host": ctx.host, "prompt": "hi", link: parent})
    lid = response["launch"]
    ctx.api.claim_launch(HARNESS, lid)
    path = fake.transcript(WS)
    fake.write(path, prompt("hi"), text_reply())
    found = host.session_for_transcript(path)
    assert found is not None
    item = ctx.api.get_launch(HARNESS, lid)
    save_launch_links(
        ctx.state,
        HARNESS,
        found.session_id,
        lid,
        item.get("parent"),
        item.get("origin"),
    )
    ctx.api.link_launch(HARNESS, lid, found.session_id)
    Syncer(ctx, found, WS).run()
    fake.write(path, prompt("again"), text_reply())
    Syncer(ctx, found, WS).run()
    assert ctx.api.get_launch(HARNESS, lid)["session"] == found.session_id
    links = ctx.api.manifest(HARNESS, found.session_id)["metadata"]["links"]
    assert links == {"launch": lid, link: parent}
    # Only a parent hides the session from the top-level list.
    top = {s["session_id"] for s in ctx.api.sessions(top_level="1")}
    assert (found.session_id in top) == (link == "origin")
    assert [s["session_id"] for s in ctx.api.sessions(**{link: parent})] == [
        found.session_id
    ]


@pytest.mark.parametrize("policy", ["true", '"own"'])
def test_launch_cli_local(
    policy: str,
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:

    (tmp_path / "none.toml").write_text(f"launches = {policy}\n")
    values = {
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "HYPERSPACE_CONFIG": str(tmp_path / "none.toml"),
        "HYPERSPACE_URL": "http://127.0.0.1:9",
        "HYPERSPACE_TOKEN": "unused",
        "HYPERSPACE_HOST": "laptop",
        "CLAUDE_CONFIG_DIR": str(fake.root),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)

    def context(cfg: Config, state: State) -> Context:
        return Context(
            api=server.api("laptop"), state=state, adapter=ClaudeCode(), host=cfg.host
        )

    monkeypatch.setattr("hyperspace_client.cli._context", context)
    sid = str(uuid.uuid4())
    original = Ticker.launch_pending

    def start(ticker: Ticker, launch_id: str | None = None) -> None:
        run = cast(Launcher, ticker.driver)

        def bg(
            argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
        ) -> RunResult:
            path = fake.root / "jobs" / "localjob" / "state.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"sessionId": sid, "cwd": cwd}))
            return RunResult(0, "backgrounded · localjob")

        run.run_claude = bg
        original(ticker, launch_id)

    monkeypatch.setattr(Ticker, "launch_pending", start)
    local = State(tmp_path / "register")
    ctx = context(load(), local)
    register_host(ctx)
    other = ctx.api.launch(HARNESS, {"host": ctx.host, "prompt": "not this command"})
    with server.api("other") as remote:
        foreign = remote.launch(HARNESS, {"host": ctx.host, "prompt": "foreign"})
    ctx.api.close()
    local.close()
    assert main(["launch", "--wait", "--json", "hello"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["session"] == sid
    api = server.api("laptop")
    assert api.get_launch(HARNESS, other["launch"])["state"] == "pending"
    assert api.get_launch(HARNESS, foreign["launch"])["state"] == "pending"
    queued = api.launch(HARNESS, {"host": "laptop", "prompt": "later"})
    api.close()
    assert main(["launch", "--cancel", queued["launch"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "cancelled"


def _direct_cli(
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str = "",
) -> list[tuple[list[str], str]]:
    """Run `hyperspace launch` as the host `agent-1`, whose credential does not
    have `launch`. Return the argv and the session of each `claude --bg`."""
    (tmp_path / "direct.toml").write_text(config)
    values = {
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "HYPERSPACE_CONFIG": str(tmp_path / "direct.toml"),
        "HYPERSPACE_URL": "http://127.0.0.1:9",
        "HYPERSPACE_TOKEN": "unused",
        "HYPERSPACE_HOST": "agent-1",
        "CLAUDE_CONFIG_DIR": str(fake.root),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        "hyperspace_client.cli._context",
        lambda cfg, state: Context(
            api=server.api("agent"), state=state, adapter=ClaudeCode(), host=cfg.host
        ),
    )
    calls: list[tuple[list[str], str]] = []
    original = Ticker.launch_direct

    def start(ticker: Ticker, item: LaunchRequest) -> launch_common.DirectLaunch:
        run = cast(Launcher, ticker.driver)

        def bg(
            argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
        ) -> RunResult:
            path = fake.transcript(cwd)
            calls.append((argv, path.stem))
            fake.write(path, prompt("hello", cwd=cwd))
            job = fake.root / "jobs" / path.stem[:8] / "state.json"
            job.parent.mkdir(parents=True)
            job.write_text(json.dumps({"sessionId": path.stem, "cwd": cwd}))
            return RunResult(0, f"backgrounded · {path.stem[:8]}")

        run.run_claude = bg
        return original(ticker, item)

    monkeypatch.setattr(Ticker, "launch_direct", start)
    return calls


def test_direct_launch_cli(
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _direct_cli(server, fake, tmp_path, monkeypatch)
    origin = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", origin)
    monkeypatch.chdir(tmp_path)
    assert main(["launch", "--json", "--model", "m1", "hello"]) == 0
    captured = capsys.readouterr()
    assert "direct launch: no launch record" in captured.err
    result = json.loads(captured.out)
    sid = result["session"]
    assert result["state"] == "started" and result["host"] == "agent-1"
    assert "launch" not in result
    argv, started = calls[0]
    assert started == sid and len(calls) == 1
    assert "--settings" not in argv and "--model=m1" in argv
    assert argv[-3:] == ["--bg", "--", "hello"]
    state = State(tmp_path / "xdg" / "hyperspace")
    ctx = Context(
        api=server.api("agent"),
        state=state,
        adapter=ClaudeCode(fake.root),
        host="agent-1",
    )
    try:
        assert json.loads(state.get(f"launch_links:{HARNESS}:{sid}") or "{}") == {
            "origin": origin
        }
        assert ctx.api.pending_launches(HARNESS) == []
        found = ctx.adapter.session_for_transcript(fake.transcript(str(tmp_path), sid))
        assert found is not None
        Syncer(ctx, found, str(tmp_path)).run()
        links = ctx.api.manifest(HARNESS, sid)["metadata"]["links"]
        assert links == {"origin": origin}
        # A follow-up is a task of its own, so the list of open work shows it.
        listed = ctx.api.sessions(open="1", top_level="1")
        assert [s["session_id"] for s in listed] == [sid]
    finally:
        ctx.api.close()
        state.close()
    assert main(["launch", "--wait", "again"]) == 0
    assert capsys.readouterr().out == calls[1][1] + "\n"


def test_direct_launch_cli_uses_the_running_limit(
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _direct_cli(server, fake, tmp_path, monkeypatch)
    monkeypatch.setattr(
        launch_common, "running_limit", lambda state_dir, host, config_dir: 7
    )
    seen: list[int] = []
    wrapped = Ticker.launch_direct

    def record(ticker: Ticker, item: LaunchRequest) -> launch_common.DirectLaunch:
        seen.append(ticker.driver.max_sessions)
        return wrapped(ticker, item)

    monkeypatch.setattr(Ticker, "launch_direct", record)
    monkeypatch.chdir(tmp_path)
    assert main(["launch", "hi"]) == 0
    assert seen == [7] and len(calls) == 1


@pytest.mark.parametrize("case", ["off", "parent", "remote"])
def test_direct_launch_cli_refusals(
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    calls = _direct_cli(
        server,
        fake,
        tmp_path,
        monkeypatch,
        "launches = false\n" if case == "off" else "",
    )
    monkeypatch.chdir(tmp_path)
    if case == "parent":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "not a session")
    argv = ["launch", "--json", "hi"]
    if case == "remote":
        argv[1:1] = ["--host", "laptop"]
    # An invalid `CLAUDE_CODE_SESSION_ID` is a usage error, as for `status`.
    assert main(argv) == (2 if case == "parent" else 1)
    captured = capsys.readouterr()
    assert not calls
    if case == "off":
        assert json.loads(captured.out) == {
            "state": "failed",
            "host": "agent-1",
            "reason": "launches are off on this host",
        }
    elif case == "parent":
        assert "CLAUDE_CODE_SESSION_ID: invalid session id" in captured.err
    else:
        assert "direct launch" not in captured.err
        with server.api("laptop") as api:
            assert api.pending_launches(HARNESS) == []


@pytest.mark.parametrize("mode", ["error", "missing", "cwd", "workspace", "capped"])
def test_direct_launch_failures(
    ctx: Context, host: Host, tmp_path: Path, mode: str
) -> None:
    calls: list[list[str]] = []
    sid = str(uuid.uuid4())

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        if mode == "error":
            return RunResult(1, "start failed\nmore detail")
        if mode == "cwd":
            path = host.config_dir / "jobs" / "job1" / "state.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"sessionId": sid, "cwd": "/wrong"}))
        return RunResult(0, "backgrounded · job1")

    if mode == "capped":
        host.live = ["running"]
    workspace = str(tmp_path / "missing") if mode == "workspace" else str(tmp_path)
    run = Launcher(ctx, host, FAKE, 60, None, run_claude=bg, max_sessions=1)
    result = run.launch_direct(
        {"host": ctx.host, "prompt": "hi", "workspace": workspace, "parent": sid}
    )
    assert result.session is None and result.reason
    assert len(calls) == (0 if mode in ("workspace", "capped") else 1)
    if mode == "error":
        assert result.reason == "start failed" and result.job is None
    if mode == "capped":
        assert result.reason == "the host is at its limit of 1 Claude Code processes"
    if mode in ("missing", "cwd"):
        assert result.job == "job1"
        assert "do not retry" in result.reason
    assert ctx.state.get(f"launch_links:{HARNESS}:{sid}") is None


def test_launch_claim_race(
    ctx: Context, host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    register_host(ctx)
    item = ctx.api.launch(
        HARNESS, {"host": ctx.host, "prompt": "hi", "workspace": str(tmp_path)}
    )
    pending = ctx.api.pending_launches(HARNESS)
    monkeypatch.setattr(ctx.api, "pending_launches", lambda harness: pending)
    calls: list[list[str]] = []

    def start(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        return RunResult(0, "no job id")

    first = Launcher(ctx, host, FAKE, 60, None, run_claude=start)
    second = Launcher(ctx, host, FAKE, 60, None, run_claude=start)
    first.launch_pending()
    second.launch_pending()
    assert len(calls) == 1
    assert ctx.api.get_launch(HARNESS, item["launch"])["state"] == "claimed"


def test_launch_heartbeat_off(
    ctx: Context, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(ctx.api, "heartbeat", requests.append)
    run = Launcher(ctx, host, FAKE, 60, None, stay=True, launches=False)
    run.tick()
    assert requests and "launches" not in requests[0]


@pytest.mark.parametrize("value", ['"own"', "true", "false", '"yes"', "1", '"all"'])
def test_launches_config(tmp_path: Path, value: str) -> None:
    path = tmp_path / "config.toml"
    assert load({}, path).launches is True
    path.write_text(f"launches = {value}\n")
    if value in ('"own"', "true", "false"):
        expected = {'"own"': "own", "true": True, "false": False}[value]
        assert load({}, path).launches == expected
    else:
        with pytest.raises(ConfigError, match='launches must be true, false or "own"'):
            load({}, path)


@pytest.mark.parametrize("runner_mode", [False, True])
@pytest.mark.parametrize("capped", [False, True])
def test_launch_own_tick(
    ctx: Context,
    host: Host,
    server: Server,
    runner_mode: bool,
    capped: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    register_host(ctx)
    bg = Bg()
    run = Launcher(
        ctx,
        host,
        FAKE,
        60,
        None,
        resume_held=runner_mode,
        stay=True,
        launches="own",
        max_sessions=1,
        run_claude=bg,
    )
    if capped:
        host.live = [str(uuid.uuid4())]
    run.tick()
    own = ctx.api.launch(HARNESS, {"host": ctx.host, "prompt": "local"})
    assert own["verdict"] == "queued"
    with server.api("other") as other:
        foreign = other.launch(HARNESS, {"host": ctx.host, "prompt": "foreign"})
    assert foreign["verdict"] == "queued"
    with caplog.at_level(logging.INFO):
        run.tick()
    result = ctx.api.get_launch(HARNESS, foreign["launch"])
    assert result["state"] == "failed"
    assert result["reason"] == FOREIGN_LAUNCH
    assert ctx.api.get_launch(HARNESS, own["launch"])["state"] == "pending"
    assert not bg.calls
    assert (
        sum("rejected foreign launch" in record.message for record in caplog.records)
        == 1
    )


def test_launch_own_claim_race(
    ctx: Context,
    host: Host,
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another claimer takes the first launch after the list: the pass skips
    # it and fails the next one.
    register_host(ctx)
    with server.api("other") as other:
        item = other.launch(HARNESS, {"host": ctx.host, "prompt": "foreign"})
        later = other.launch(HARNESS, {"host": ctx.host, "prompt": "foreign 2"})
    pending = ctx.api.pending_launches(HARNESS)
    ctx.api.claim_launch(HARNESS, item["launch"])
    monkeypatch.setattr(ctx.api, "pending_launches", lambda harness: pending)
    run = Launcher(ctx, host, FAKE, 60, None, stay=True, launches="own")
    run.reject_foreign_launches()
    assert ctx.api.get_launch(HARNESS, item["launch"])["state"] == "claimed"
    result = ctx.api.get_launch(HARNESS, later["launch"])
    assert (result["state"], result.get("reason")) == ("failed", FOREIGN_LAUNCH)


def test_launch_defaults() -> None:
    options = ["--model", "host", "--effort=low"]
    assert check_claude_args(options) == options
    assert launch_argv(FAKE, options, cast(Launch, {"prompt": "hi"})) == [
        FAKE,
        *options,
        "--bg",
        "--",
        "hi",
    ]
    assert launch_argv(
        FAKE,
        options,
        cast(Launch, {"prompt": "hi", "model": "request", "effort": "high"}),
    ) == [FAKE, "--model=request", "--effort=high", "--bg", "--", "hi"]


@pytest.mark.parametrize("outcome", [None, 0])
def test_launch_timeout_and_cap(
    ctx: Context, host: Host, tmp_path: Path, outcome: int | None
) -> None:
    register_host(ctx)
    item = ctx.api.launch(
        HARNESS, {"host": ctx.host, "prompt": "hi", "workspace": str(tmp_path)}
    )
    calls: list[list[str]] = []

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        return RunResult(outcome, "")

    run = Launcher(ctx, host, FAKE, 60, None, run_claude=bg, max_sessions=0)
    run.launch_pending()
    assert not calls
    run.max_sessions = 1
    run.launch_pending()
    run.launch_pending()
    assert len(calls) == 1
    assert ctx.api.get_launch(HARNESS, item["launch"])["state"] == "claimed"


def test_launch_marker_child_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HYPERSPACE_LAUNCH", "l_one")
    monkeypatch.setenv("HYPERSPACE_LAUNCH_PARENT", "parent")
    monkeypatch.setenv("HYPERSPACE_LAUNCH_ORIGIN", "origin")
    assert "HYPERSPACE_LAUNCH" not in harness_api.child_env()
    assert "HYPERSPACE_LAUNCH_PARENT" not in harness_api.child_env()
    assert "HYPERSPACE_LAUNCH_ORIGIN" not in harness_api.child_env()
    assert (
        ClaudeCode.launch_marker(
            "startup",
            {"HYPERSPACE_LAUNCH": "l_one", "CLAUDE_JOB_DIR": "/jobs/parent12"},
            "child123-session",
        )
        is None
    )


@pytest.mark.parametrize("rejection", [None, 409, 404])
def test_sync_first_launch_link(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rejection: int | None,
) -> None:
    register_host(ctx)
    origin = session(ctx, fake)
    item = ctx.api.launch(HARNESS, {"host": ctx.host, "prompt": "hi", "origin": origin})
    ctx.api.claim_launch(HARNESS, item["launch"])
    path = fake.transcript(WS)
    fake.write(path, prompt("hi"))
    found = host.session_for_transcript(path)
    assert found is not None
    save_launch_links(
        ctx.state, HARNESS, found.session_id, item["launch"], None, origin
    )
    calls: list[str] = []
    original = ctx.api.link_launch

    def link(harness: str, lid: str, sid: str) -> None:
        calls.append(sid)
        if rejection:
            raise ApiError(rejection, "rejected")
        original(harness, lid, sid)

    monkeypatch.setattr(ctx.api, "link_launch", link)
    Syncer(ctx, found, WS).run()
    fake.write(path, text_reply())
    Syncer(ctx, found, WS).run()
    assert calls == [found.session_id]
    links = ctx.state.session(HARNESS, found.session_id).metadata.get("links", {})
    if rejection == 409:
        assert "launch" not in links and "origin" not in links
        assert ctx.state.get(f"launch_links:{HARNESS}:{found.session_id}") is None
    if rejection:
        assert (
            sum("session link rejected" in r.getMessage() for r in caplog.records) == 1
        )
    else:
        assert (
            ctx.api.get_launch(HARNESS, item["launch"])["session"] == found.session_id
        )


@pytest.mark.parametrize("source", ["startup", "resume"])
def test_handle_launch_marker(
    fake: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    path = fake.transcript(WS)
    fake.write(path, prompt("hi"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake.root))
    monkeypatch.setenv("CLAUDE_JOB_DIR", str(fake.root / "jobs" / path.stem[:8]))
    monkeypatch.setenv("HYPERSPACE_LAUNCH", "l_marker")
    monkeypatch.setenv("HYPERSPACE_LAUNCH_PARENT", "parent")
    monkeypatch.setenv("HYPERSPACE_LAUNCH_ORIGIN", "origin")
    cfg = Config(state_dir=tmp_path / "marker-state")
    handle(
        {
            "hook_event_name": "SessionStart",
            "transcript_path": str(path),
            "cwd": WS,
            "source": source,
        },
        cfg,
        start=lambda args: None,
    )
    state = State(cfg.state_dir)
    try:
        links = state.session(HARNESS, path.stem).metadata.get("links", {})
        assert links == (
            {"launch": "l_marker", "parent": "parent", "origin": "origin"}
            if source == "startup"
            else {}
        )
    finally:
        state.close()


@pytest.mark.parametrize("link", ["parent", "origin"])
def test_launch_parent_env(
    ctx: Context, fake: FakeClaude, host: Host, tmp_path: Path, link: str
) -> None:
    register_host(ctx)
    parent = session(ctx, fake)
    ctx.api.launch(
        HARNESS,
        {
            "host": ctx.host,
            "prompt": "hi",
            link: parent,
            "workspace": str(tmp_path),
        },
    )
    var = "HYPERSPACE_LAUNCH_" + link.upper()

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        assert var not in env
        marker = json.loads(argv[argv.index("--settings") + 1])["env"]
        assert marker[var] == parent
        assert len(marker) == 2
        return RunResult(None, "")

    Launcher(ctx, host, FAKE, 60, None, run_claude=bg).launch_pending()


def test_launch_workspace_realpath(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(ws)
    state = tmp_path / "jobs" / "job" / "state.json"
    state.parent.mkdir(parents=True)
    sid = str(uuid.uuid4())
    state.write_text(json.dumps({"sessionId": sid, "cwd": str(alias) + "/../alias/"}))
    assert launch_session(tmp_path, "job", str(ws)) == sid
    assert launch_job_id("note backgrounded · job") is None
    assert launch_job_id("backgrounded · job extra") is None
    idle = "backgrounded · job (idle — send a prompt to start)"
    assert launch_job_id(idle) == "job"
    assert launch_job_id("\x1b[32mbackgrounded · job\x1b[0m") == "job"


@pytest.mark.parametrize("terminal", ["failed", "cancelled"])
def test_launch_cli_wait_failure(
    ctx: Context,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("hyperspace_client.cli._context", lambda cfg, state: ctx)
    monkeypatch.setattr(ctx.api, "require_capability", lambda capability: None)
    requests: list[dict[str, Any]] = []

    def post(harness: str, body: dict[str, Any]) -> dict[str, str]:
        requests.append(dict(body))
        if len(requests) == 1:
            raise httpx.ConnectError("lost response")
        return {"launch": "l_retry", "verdict": "queued"}

    monkeypatch.setattr(ctx.api, "launch", post)
    monkeypatch.setattr(
        ctx.api,
        "get_launch",
        lambda harness, lid: {
            "launch": lid,
            "state": terminal,
            "reason": "not started",
        },
    )
    assert main(["launch", "--host", "other-host", "--wait", "hi"]) == 1
    captured = capsys.readouterr()
    assert "l_retry" in captured.err and "queued" in captured.err
    assert requests[0] == requests[1]


def test_launch_cli_local_error(
    ctx: Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    register_host(ctx)
    monkeypatch.setattr("hyperspace_client.cli._context", lambda cfg, state: ctx)

    def broken(ticker: Ticker, launch_id: str | None = None) -> bool:
        raise RuntimeError("local pass failed")

    monkeypatch.setattr(Ticker, "launch_pending", broken)
    monkeypatch.setenv("HYPERSPACE_HOST", ctx.host)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert main(["launch", "--json", "hi"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["state"] == "cancelled"
    assert "not started; launch was cancelled" in captured.err


@pytest.mark.parametrize("running", [None, 2])
def test_launch_cli_local_limit(
    ctx: Context,
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    running: int | None,
) -> None:
    """The local pass uses the limit of the running launcher. If none runs,
    it uses its own limit. The error states the limit and its source."""
    register_host(ctx)
    monkeypatch.setattr("hyperspace_client.cli._context", lambda cfg, state: ctx)
    monkeypatch.setenv("HYPERSPACE_HOST", ctx.host)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HYPERSPACE_LAUNCHER_MAX_SESSIONS", "5")
    looked: list[tuple[str, Path]] = []

    def limit(state_dir: Path, name: str, config_dir: Path) -> int | None:
        looked.append((name, config_dir))
        return running

    monkeypatch.setattr(launch_common, "running_limit", limit)
    host.live = ["a", "b"] if running else ["a", "b", "c", "d", "e"]
    assert main(["launch", "--json", "hi"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["state"] == "cancelled"
    assert looked == [(ctx.host, host.config_dir)]
    source = "the running launcher" if running else "the client configuration"
    assert (
        f"not started: this host is at its limit of {running or 5} Claude Code "
        f"processes (launcher_max_sessions of {source}), and no launcher on it "
        "takes launches; launch was cancelled"
    ) in captured.err


def test_local_launch_does_not_list(
    ctx: Context, host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_host(ctx)
    item = ctx.api.launch(
        HARNESS, {"host": ctx.host, "prompt": "hi", "workspace": str(tmp_path)}
    )

    def no_list(harness: str) -> list[Launch]:
        raise AssertionError("a local launch must not list pending requests")

    monkeypatch.setattr(ctx.api, "pending_launches", no_list)

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        return RunResult(None, "")

    run = Launcher(ctx, host, FAKE, 60, None, run_claude=bg)
    run.launch_pending(item["launch"])
    assert ctx.api.get_launch(HARNESS, item["launch"])["state"] == "claimed"


def test_launch_cli_show(
    server: Server,
    ctx: Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    register_host(ctx)

    def context(cfg: Config, state: State) -> Context:
        return Context(
            api=server.api("laptop"), state=state, adapter=ClaudeCode(), host="laptop"
        )

    monkeypatch.setattr("hyperspace_client.cli._context", context)
    with server.api("other") as caller:
        started = caller.launch(HARNESS, {"host": "laptop", "prompt": "secret plan"})
        failed = caller.launch(HARNESS, {"host": "laptop", "prompt": "secret plan"})
    ctx.api.claim_launch(HARNESS, started["launch"])
    ctx.api.link_launch(HARNESS, started["launch"], "new-1")
    ctx.api.claim_launch(HARNESS, failed["launch"])
    ctx.api.fail_launch(HARNESS, failed["launch"], "claude: unknown option")
    record = ctx.api.get_launch(HARNESS, started["launch"])

    assert main(["launch", "--show", started["launch"]]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"launch:   {started['launch']}",
        "state:    started",
        "host:     laptop",
        "caller:   other",
        f"created:  {record['created']}",
        f"updated:  {record['updated']}",
        "session:  new-1",
    ]
    assert main(["launch", "--show", started["launch"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == record
    # A failed launch shows the reason. The result does not change the exit
    # code of --show.
    assert main(["launch", "--show", failed["launch"]]) == 0
    out = capsys.readouterr().out
    assert "reason:   claude: unknown option" in out.splitlines()
    assert "session" not in out

    # The prompt is never printed, also if the server sends it.
    original = Api.get_launch

    def with_prompt(api: Api, harness: str, launch: str) -> Launch:
        item = original(api, harness, launch)
        item["prompt"] = "secret plan"
        return item

    monkeypatch.setattr(Api, "get_launch", with_prompt)
    for extra in ([], ["--json"]):
        assert main(["launch", "--show", started["launch"], *extra]) == 0
        out = capsys.readouterr().out
        assert "new-1" in out and "secret plan" not in out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--show", "l_missing"], "hyperspace: 404 not_found: launch"),
        (["--show", "l_1", "--cancel", "l_1"], "--show cannot have --cancel"),
        (["--show", "l_1", "hi"], "--show cannot have a prompt"),
        (["--show", "l_1", "--stdin"], "--show cannot have a prompt"),
        (["--cancel", "l_1", "--stdin"], "--cancel cannot have a prompt"),
        (["--show", "l_1", "--brief-file", "missing"], "--show cannot have a prompt"),
        (
            ["--cancel", "l_1", "--brief-file", "missing"],
            "--cancel cannot have a prompt",
        ),
    ],
)
def test_launch_cli_show_errors(
    ctx: Context,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    message: str,
) -> None:
    monkeypatch.setattr("hyperspace_client.cli._context", lambda cfg, state: ctx)
    assert main(["launch", *argv]) == 1
    captured = capsys.readouterr()
    assert message in captured.err and captured.out == ""


@pytest.fixture(params=["--stdin", "--brief-file"])
def brief_args(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    text = "  line one\n'quoted' and \"café\" $(echo hi)  \n\n"
    if request.param == "--stdin":
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        return ["--stdin"]
    path = tmp_path / "my brief.md"
    path.write_text(text, encoding="utf-8", newline="\r\n")
    return ["--brief-file", str(path)]


def test_direct_launch_cli_prompt(
    server: Server,
    fake: FakeClaude,
    brief_args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _direct_cli(server, fake, tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert main(["launch", "--json", *brief_args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "started"
    assert calls[0][0][-3:] == [
        "--bg",
        "--",
        "  line one\n'quoted' and \"café\" $(echo hi)  ",
    ]


def test_server_launch_cli_prompt(
    server: Server,
    brief_args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "client.toml").write_text("")
    for key, value in {
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "HYPERSPACE_CONFIG": str(tmp_path / "client.toml"),
        "HYPERSPACE_URL": "http://127.0.0.1:9",
        "HYPERSPACE_TOKEN": "unused",
        "HYPERSPACE_HOST": "laptop",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        "hyperspace_client.cli._context",
        lambda cfg, state: Context(
            api=server.api("laptop"), state=state, adapter=ClaudeCode(), host=cfg.host
        ),
    )
    with server.api("agent") as api:
        api.register_host({})
    assert main(["launch", "--host", "agent-1", *brief_args]) == 0
    lid = capsys.readouterr().out.strip()
    with server.api("agent") as api:
        pending = api.pending_launches(HARNESS)
    matched = [item for item in pending if item["launch"] == lid]
    assert len(matched) == 1
    assert matched[0]["prompt"] == "  line one\n'quoted' and \"café\" $(echo hi)  "


@pytest.mark.parametrize("named", [False, True])
def test_launch_real_announcement(named: bool) -> None:
    output = (
        "backgrounded · 1c5c3d7c"
        + (" · env-probe" if named else "")
        + "\n  claude attach 1c5c3d7c    open in this terminal\n"
    )
    assert launch_job_id(output) == "1c5c3d7c"


@pytest.mark.parametrize("settings", [["--settings", "{}"], ["--settings={}"]])
def test_host_settings_disable_marker(settings: list[str]) -> None:
    argv = launch_argv(
        FAKE, settings, cast(Launch, {"launch": "l_one", "prompt": "hi"})
    )
    assert argv == [FAKE, *settings, "--bg", "--", "hi"]


def test_fake_launch_settings_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "job")
    monkeypatch.setenv("FAKE_CLAUDE_JOB", sid[:8])
    monkeypatch.setenv(
        "FAKE_CLAUDE_JOB_STATE", json.dumps({"sessionId": sid, "cwd": str(tmp_path)})
    )
    monkeypatch.setenv("HYPERSPACE_LAUNCH", "l_wrong_daemon_marker")
    argv = launch_argv(
        FAKE,
        [],
        cast(Launch, {"launch": "l_right", "origin": "origin", "prompt": "hi"}),
    )
    result = run_bg(argv, str(tmp_path), 10, {})
    assert result.returncode == 0
    env = json.loads((tmp_path / "jobs" / sid[:8] / "environment.json").read_text())
    env["CLAUDE_JOB_DIR"] = str(tmp_path / "jobs" / sid[:8])
    assert ClaudeCode.launch_marker("startup", env, sid) == ("l_right", None, "origin")


@pytest.mark.parametrize(
    "guard",
    [
        "none",
        "socket",
        "roster",
        "registry",
        "running",
        "bad-roster",
        "bad-state",
        "wrong-id",
    ],
)
def test_unstick_abandoned_job(
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
) -> None:
    sid = str(uuid.uuid4())
    path = job(
        fake,
        sid[:8],
        sid,
        state="blocked",
        tempo="idle",
        inFlight={},
        needs="input",
        block={},
        extra="kept",
    )
    path.chmod(0o640)
    control = tmp_path / "control.sock"
    monkeypatch.setattr(host, "control_socket", lambda: control)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if guard == "socket":
            listener.bind(str(control))
            listener.listen()
        if guard in ("roster", "bad-roster"):
            roster = fake.root / "daemon" / "roster.json"
            roster.parent.mkdir(parents=True)
            roster.write_text(
                json.dumps({"workers": {sid[:8]: {"pid": os.getpid()}}})
                if guard == "roster"
                else "invalid"
            )
        if guard == "registry":
            monkeypatch.setattr(host, "live_processes", lambda: [[sid]])
        if guard == "running":
            host.live.append(sid)
        if guard == "bad-state":
            path.write_text("invalid")
        if guard == "wrong-id":
            path.write_text(json.dumps({"sessionId": str(uuid.uuid4())}))
        old = path.read_bytes()
        # Keep the original job identity even when the file changes.
        original = claude_code_mod.Job(sid[:8], 0, sid, (sid,))
        assert host.unstick_job(original) is (guard == "none")
        if guard != "none":
            assert path.read_bytes() == old
        else:
            record = json.loads(path.read_text())
            assert record["state"] == record["detail"] == "stopped"
            assert record["tempo"] == "idle"
            assert record["extra"] == "kept"
            assert record["updatedAt"] == record["firstTerminalAt"]
            assert record["updatedAt"].endswith("Z")
            assert not {"inFlight", "needs", "block"} & record.keys()
            assert path.stat().st_mode & 0o777 == 0o640
    finally:
        listener.close()


@pytest.mark.parametrize("sweep", [False, True])
def test_failed_removal_unsticks_and_retries(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sweep: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid = held_session(ctx, fake, tmp_path / "ws")
    set_status(ctx, sid, "done" if sweep else "working")
    path = job(fake, sid[:8], sid, state="blocked", tempo="idle")
    monkeypatch.setattr(host, "control_socket", lambda: tmp_path / "missing.sock")
    run = runner(ctx, host, Bg(), Clock())
    fake_jobs(fake, monkeypatch, run)
    original = run.run_rm
    calls = 0

    def rm(argv: list[str]) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 1, "background service may be restarting"
        assert json.loads(path.read_text())["state"] == "stopped"
        return original(argv)

    if sweep:
        close_job(
            ctx, host, next(j for j in host.jobs() if j.short == sid[:8]), "claude", rm
        )
    else:
        run.run_rm = rm
        assert run.resume(sid, RESUME_WORKING)
    assert calls == 2
    assert "marked abandoned job" in caplog.text


def test_control_socket_uses_lexical_absolute_config_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.delenv("TERMUX_VERSION", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    digest = hashlib.sha256(str(link).encode()).hexdigest()[:8]
    assert ClaudeCode(link).control_socket() == Path(
        f"/tmp/cc-daemon-{os.getuid()}/{digest}/control.sock"
    )


@pytest.mark.parametrize(
    "guard",
    [
        "stale-socket",
        "socket-error",
        "dead-roster",
        "job-registry",
        "foreign-job",
        "foreign-prefix",
        "foreign-session",
        "bad-registry",
        "final",
        "ambiguous",
    ],
)
def test_unstick_additional_guards(
    fake: FakeClaude,
    host: Host,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    guard: str,
) -> None:
    caplog.set_level(logging.INFO, logger="hyperspace")
    sid = str(uuid.uuid4())
    path = job(fake, sid[:8], sid, state="blocked", tempo="idle")
    control = tmp_path / "control.sock"
    monkeypatch.setattr(host, "control_socket", lambda: control)
    if guard == "stale-socket":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(control))
        sock.close()
    if guard == "socket-error":
        monkeypatch.setattr(host, "control_socket", lambda: Path("/" + "x" * 200))
    if guard == "dead-roster":
        roster = fake.root / "daemon" / "roster.json"
        roster.parent.mkdir(parents=True)
        roster.write_text(json.dumps({"workers": {sid[:8]: {"pid": 99999999}}}))
    if guard in (
        "job-registry",
        "foreign-job",
        "foreign-prefix",
        "foreign-session",
        "bad-registry",
    ):
        registry = fake.root / "sessions" / "entry.json"
        registry.parent.mkdir(parents=True)
        entry: dict[str, Any] = {"jobId": sid[:8], "pid": os.getpid()}
        if guard.startswith("foreign"):
            entry.update(pidDomain="other-domain", pid=99999999)
        if guard == "foreign-prefix":
            entry.pop("jobId")
            entry["sessionId"] = sid[:8] + "-other"
        if guard == "foreign-session":
            entry.update(sessionId=sid, kind="bg")
        registry.write_text("invalid" if guard == "bad-registry" else json.dumps(entry))
    if guard == "final":
        path.write_text(
            json.dumps({"sessionId": sid, "state": "done", "tempo": "idle"})
        )
    candidates = () if guard == "ambiguous" else (sid,)
    original = claude_code_mod.Job(sid[:8], 0, sid, candidates)
    before = path.read_bytes()
    succeeds = guard in ("stale-socket", "dead-roster")
    assert host.unstick_job(original) is succeeds
    if not succeeds:
        assert path.read_bytes() == before
        assert not host.unstick_job(original)
        assert caplog.text.count("not marked stopped") == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_sweep_rechecks_kill_unconfirmed(
    ctx: Context,
    fake: FakeClaude,
    host: Host,
    legacy: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sid = session(ctx, fake)
    mark(ctx, sid, "done")
    job(fake, "aa", sid, state="blocked", tempo="idle")
    original = next(j for j in host.jobs() if j.short == "aa")
    reason = "couldn't remove aa — the background service may be restarting"
    clock = Clock()
    rm = Rm(ctx, 1, reason)
    run = launcher(ctx, host, rm, clock)
    if legacy:
        record_refusal(ctx.state, host, original, reason)
    # A live daemon prevents the first attempt from rewriting the job.
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    control = tmp_path / "control.sock"
    listener.bind(str(control))
    listener.listen()
    monkeypatch.setattr(host, "control_socket", lambda: control)
    try:
        run.sweep([])
    finally:
        listener.close()
    assert len(rm.calls) == 1
    clock.t += RECHECK + 1
    run.sweep([])
    assert len(rm.calls) == 3
    current = next(j for j in host.jobs() if j.short == "aa")
    saved = load_unclosed(ctx.state, host)["aa"]
    assert saved["recheck"]
    assert saved["mtime"] == current.mtime
    assert saved["mtime"] != original.mtime
    run.sweep([])
    assert len(rm.calls) == 3


def test_direct_launch_cli_in_an_untrusted_workspace(
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _direct_cli(server, fake, tmp_path, monkeypatch)
    config = fake.root / ".claude.json"
    config.write_text(json.dumps({"numStartups": 1}))
    work = tmp_path / "new-repo"
    work.mkdir()
    monkeypatch.chdir(work)
    assert main(["launch", "--json", "hi"]) == 1
    captured = capsys.readouterr()
    assert not calls and captured.out == ""
    assert f"Claude Code does not trust the workspace {work}." in captured.err
    assert f"hyperspace trust {work}" in captured.err
    assert "direct launch" not in captured.err
    # The trust must be on the target host.
    assert main(["launch", "--trust", "--host", "laptop", "hi"]) == 1
    assert "--trust needs a launch on this host" in capsys.readouterr().err
    assert main(["launch", "--trust", "--brief-file", "missing"]) == 1
    assert "cannot read brief file" in capsys.readouterr().err
    assert json.loads(config.read_text()) == {"numStartups": 1}
    assert main(["launch", "--trust", "--json", "hi"]) == 0
    captured = capsys.readouterr()
    assert f"Claude Code: trusts {work} (added)" in captured.err
    assert json.loads(captured.out)["state"] == "started" and len(calls) == 1
    body = json.loads(config.read_text())
    assert body["numStartups"] == 1
    assert body["projects"][str(work)] == {"hasTrustDialogAccepted": True}
    # The workspace is trusted now, so a launch with no --trust starts.
    assert main(["launch", "again"]) == 0 and len(calls) == 2


def test_launcher_fails_a_launch_in_an_untrusted_workspace(
    ctx: Context, host: Host, tmp_path: Path
) -> None:
    register_host(ctx)
    work = tmp_path / "new-repo"
    work.mkdir()
    item = ctx.api.launch(
        HARNESS, {"host": ctx.host, "prompt": "hi", "workspace": str(work)}
    )
    calls: list[list[str]] = []

    def bg(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        calls.append(argv)
        return RunResult(None, "")

    run = Launcher(ctx, host, FAKE, 60, None, run_claude=bg)
    run.core.trust = ClaudeTrust("claude", tmp_path / "claude.json")
    run.launch_pending()
    assert not calls
    found = ctx.api.get_launch(HARNESS, item["launch"])
    assert found["state"] == "failed"
    assert found.get("reason") == (
        f"Claude Code does not trust {work}; check the workspace, then run "
        f'"hyperspace trust {work}" on {ctx.host}'
    )
