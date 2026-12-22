# vim: filetype=python
"""The core with a harness that only a plugin knows (see "Proof of the
boundary" in the harness plugins spec): sync, status, launch, wake, attach
and restore of the fake harness of `harness_fake`, against an in-process
server. The fake program runs in the background, and the tests stop each
process that they start."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from _hs import Server, make_server
from harness_fake import HARNESS, NAME, PROGRAM, FakeDriver, FakeFiles
from hyperspace_client import attach, cli, hook_core, registry
from hyperspace_client.config import Config, harness_context
from hyperspace_client.drivers import Ticker
from hyperspace_client.harness_api import DriverOptions, Started, require
from hyperspace_client.launch_common import RESUME_WAKE
from hyperspace_client.notices import refresh_states
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_client.teleport import TeleportError, restore, send

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/stat").exists(), reason="needs /proc"
)


@dataclass
class Host:
    cfg: Config
    ctx: Context
    files: FakeFiles
    driver: FakeDriver
    workspace: str

    @property
    def ticker(self) -> Ticker:
        return Ticker(self.driver)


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
def fake_registered() -> Iterator[None]:
    registry.use(None)
    found = {h.name: h for h in registry.harnesses()}
    registry.use({**found, NAME: HARNESS})
    yield
    registry.use(None)


def make_host(
    server: Server,
    tmp_path: Path,
    name: str,
    host: str,
) -> Host:
    home = tmp_path / name / "fake-home"
    (home / "sessions").mkdir(parents=True)
    workspace = tmp_path / name / "ws"
    workspace.mkdir(parents=True)
    # The setting comes from the variable of "Settings" in the harness
    # plugins spec.
    cfg = Config(
        host=host,
        state_dir=tmp_path / name / "state",
        environ={"HYPERSPACE_FAKE_HOME": str(home)},
    )
    hctx = harness_context(cfg, HARNESS)
    files = require(HARNESS, "restorer", HARNESS.restorer)(hctx)
    assert isinstance(files, FakeFiles) and files.root == home
    ctx = Context(
        api=server.api(name), state=State(cfg.state_dir), adapter=files, host=host
    )
    register_host(ctx, force=True)
    part = require(HARNESS, "driver", HARNESS.driver)(hctx)
    options = DriverOptions(workspace=str(workspace), launches=True, max_sessions=4)
    driver = part.make(ctx, options)
    assert isinstance(driver, FakeDriver)
    return Host(cfg, ctx, files, driver, str(workspace))


@pytest.fixture
def laptop(server: Server, tmp_path: Path) -> Iterator[Host]:
    h = make_host(server, tmp_path, "laptop", "laptop")
    yield h
    stop_all(h)
    h.ctx.state.close()


def stop_all(h: Host) -> None:
    for pid in h.files.live_pids().values():
        os.kill(pid, signal.SIGTERM)
    wait_for(lambda: not h.files.live_pids())


def wait_for(check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def runs(h: Host) -> list[dict[str, Any]]:
    path = h.files.root / "runs.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def say(h: Host, sid: str, text: str) -> None:
    """Type `text` into the session, as the user does after an attach."""
    subprocess.run(
        [sys.executable, PROGRAM, str(h.files.root), "say", sid, text], check=True
    )


def launched(h: Host, prompt: str = "hello") -> str:
    """A session that a launch started. Return its id."""
    lid = h.ctx.api.launch(
        NAME, {"host": h.ctx.host, "prompt": prompt, "workspace": h.workspace}
    )["launch"]
    assert h.ticker.launch_pending() is False
    item = h.ctx.api.get_launch(NAME, lid)
    assert item["state"] == "started", item
    [run] = [r for r in runs(h) if r["launch"] == lid]
    assert (run["prompt"], run["cwd"]) == (prompt, h.workspace)
    return item["session"]


def test_launch_syncs_the_session(laptop: Host) -> None:
    sid = launched(laptop)
    assert sid in laptop.driver.live()
    manifest = laptop.ctx.api.manifest(NAME, sid)
    assert manifest["metadata"]["title"] == "hello"
    assert manifest["metadata"]["workspace"] == laptop.workspace
    assert cli.tail(laptop.ctx.api, sid, 1, NAME).splitlines() == [
        "hello",
        "ok: hello",
    ]
    # The next message of the user goes to the server at the next tick.
    say(laptop, sid, "more")
    assert laptop.ticker.tick() == [sid]
    assert laptop.ctx.api.manifest(NAME, sid)["metadata"]["record_count"] == 5


def hook(h: Host, sid: str, event: str, started: list[list[str]]) -> str:
    """Run the hook command for `event` as the harness does, with no server
    URL (so no resume check) and no detached processes."""
    payload = {"event": event, "session": sid, "cwd": h.workspace}
    return hook_core.handle(HARNESS, payload, h.cfg, start=started.append)


def sync(h: Host, sid: str) -> None:
    session = h.files.session_for_transcript(h.files.log_path(sid))
    assert session is not None
    Syncer(h.ctx, session, h.workspace).run()


def test_status_from_the_hooks(laptop: Host) -> None:
    sid = launched(laptop)
    started: list[list[str]] = []
    path = laptop.files.log_path(sid)
    out = json.loads(hook(laptop, sid, "start", started))
    assert "Hyperspace tracks this session" in out["context"][0]
    hook(laptop, sid, "prompt", started)
    sync(laptop, sid)
    assert laptop.ctx.api.state(NAME, sid)["status"]["status"] == "working"
    say(laptop, sid, "more")
    hook(laptop, sid, "stop", started)
    sync(laptop, sid)
    status = laptop.ctx.api.state(NAME, sid)["status"]
    assert (status["status"], status.get("reason")) == ("ready", "idle")
    checkpoint = ["--quiet", "sync", "--checkpoint", "--transcript", str(path)]
    assert all(
        c[: len(checkpoint)] == checkpoint for c in started if "--checkpoint" in c
    )
    assert any(c[:3] == ["--quiet", "launcher", "--if-absent"] for c in started)
    assert ["--harness", NAME] == next(
        c[3:5] for c in started if c[:3] == ["--quiet", "launcher", "--if-absent"]
    )


def test_a_wake_resumes_the_session(laptop: Host, server: Server) -> None:
    sid = launched(laptop)
    sender = server.api("sender")
    # The user stops the process; the next tick sends the heartbeat.
    laptop.driver.stop(sid, laptop.driver.live()[sid])
    ticker = laptop.ticker
    assert ticker.tick() == []
    assert sender.wake(NAME, {"session": sid})["verdict"] == "waking"
    ticker.tick()
    assert runs(laptop)[-1]["prompt"] == RESUME_WAKE
    assert runs(laptop)[-1]["cwd"] == laptop.workspace
    assert sid in laptop.driver.live()
    assert ticker.tick() == [sid]
    assert sender.wake(NAME, {"session": sid})["verdict"] == "live"


def test_the_idle_stop(laptop: Host) -> None:
    sid = launched(laptop)
    hook(laptop, sid, "prompt", [])
    hook(laptop, sid, "stop", [])
    sync(laptop, sid)
    laptop.driver.idle_stop = 1
    laptop.driver.stay = True
    ticker = laptop.ticker
    ticker.tick()
    assert sid in laptop.driver.live()
    os.utime(laptop.files.log_path(sid), (1.0, 1.0))
    ticker.stop_idle(laptop.driver.live())
    assert sid not in laptop.driver.live()


def test_attach_to_a_running_and_a_stopped_session(laptop: Host) -> None:
    sid = launched(laptop)
    ran: list[tuple[list[str], str]] = []

    def run(argv: list[str], cwd: str) -> int:
        ran.append((argv, cwd))
        return 0

    drivers = {NAME: laptop.driver}
    actions = attach.Actions(laptop.ctx, drivers, "/", run=run, say=lambda _: None)

    def row() -> attach.Row:
        found = attach.load_rows(
            laptop.ctx.state,
            drivers,
            "laptop",
            lambda: list(laptop.ctx.api.all_sessions(None, open="1")),
        )
        [r] = [r for r in found if r.session_id == sid]
        return r

    running = row()
    assert (running.action, running.local_label()) == (attach.ATTACH, "running")
    assert actions.do(running) is None
    assert ran[-1] == (
        [sys.executable, PROGRAM, str(laptop.files.root), "attach", sid],
        laptop.workspace,
    )
    # A stopped session resumes with no prompt.
    laptop.driver.stop(sid, laptop.driver.live()[sid])
    stopped = row()
    assert (stopped.action, stopped.local_label()) == (attach.RESUME, "not running")
    assert actions.do(stopped) is None
    assert runs(laptop)[-1]["prompt"] is None
    assert sid in laptop.driver.live()
    # The list names the harness from its plugin.
    assert attach.harness_names()[NAME] == "Fake Harness"


def test_attach_new(laptop: Host) -> None:
    said: list[str] = []
    actions = attach.Actions(
        laptop.ctx,
        {NAME: laptop.driver},
        laptop.workspace,
        say=said.append,
        harnesses=(NAME,),
    )

    def type_hello(argv: list[str], cwd: str) -> int:
        say(laptop, argv[-1], "hello")
        return 0

    actions.run = type_hello
    message, sid = actions.new(list, "laptop", laptop.workspace, NAME)
    assert message is None and sid is not None
    assert "Starting a fake session in" in said[0]
    assert sid in laptop.driver.live()
    assert laptop.ctx.api.manifest(NAME, sid)["metadata"]["title"] == "hello"
    # With no message, the session stops and leaves no log.
    actions.run = lambda argv, cwd: 0
    assert actions.new(list, "laptop", laptop.workspace, NAME) == (None, None)
    assert said[-1] == "The new session got no message, so the process is stopped."
    assert set(laptop.driver.live()) == {sid}
    assert set(laptop.driver.local_copies()) == {sid}


def test_restore_on_another_host(
    laptop: Host, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = launched(laptop)
    laptop.driver.stop(sid, laptop.driver.live()[sid])
    laptop.ticker.tick()
    data = laptop.files.log_path(sid).read_bytes()
    send(laptop.ctx, laptop.files, sid, "agent-1")
    assert not laptop.files.find_transcripts(sid)
    agent = make_host(server, tmp_path, "agent", "agent-1")
    try:
        result = restore(agent.ctx, agent.files, sid, agent.workspace)
        assert result.session_id == sid
        assert agent.files.log_path(sid).read_bytes() == data
        # The session resumes there, and its lease is on that host. The
        # launch marker of the caller does not go to the resumed session.
        monkeypatch.setenv("HYPERSPACE_LAUNCH", "l_caller")
        assert agent.driver.resume(sid, "go on", agent.workspace)
        agent.ticker.tick()
        lease = agent.ctx.api.state(NAME, sid)["lease"]
        assert (lease["state"], lease.get("host")) == ("held", "agent-1")
        assert runs(agent)[-1] == {
            "session": sid,
            "prompt": "go on",
            "cwd": agent.workspace,
            "launch": None,
        }
    finally:
        stop_all(agent)
        agent.ctx.state.close()


def local_session(h: Host, sid: str, *records: dict[str, Any]) -> None:
    """A session with a log of `records`, synced."""
    path = h.files.log_path(sid)
    lines = [{"type": "start", "cwd": h.workspace}, *records]
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))
    session = h.files.session_for_transcript(path)
    assert session is not None
    assert not Syncer(h.ctx, session, h.workspace).run().errors


BASE = "11111111-1111-4111-8111-111111111111"
FORKED = "22222222-2222-4222-8222-222222222222"


def test_a_session_and_the_session_that_it_depends_on(
    laptop: Host, server: Server, tmp_path: Path
) -> None:
    local_session(laptop, BASE, {"type": "prompt", "text": "a"})
    local_session(
        laptop,
        FORKED,
        {"type": "base", "session": BASE},
        {"type": "prompt", "text": "b"},
    )
    # A teleport of the base is refused while a session on this host reads its log.
    with pytest.raises(TeleportError, match=f"{FORKED} on this host read"):
        send(laptop.ctx, laptop.files, BASE, "agent-1")
    assert laptop.files.find_transcripts(BASE)
    send(laptop.ctx, laptop.files, FORKED, "agent-1")
    agent = make_host(server, tmp_path, "agent", "agent-1")
    try:
        # The restore needs the base, whose lease the laptop holds.
        with pytest.raises(TeleportError, match=f"restore of {BASE} failed"):
            restore(agent.ctx, agent.files, FORKED, agent.workspace)
        assert not agent.files.find_transcripts(FORKED)
        send(laptop.ctx, laptop.files, BASE, "agent-1")
        restore(agent.ctx, agent.files, FORKED, agent.workspace)
        for sid in (BASE, FORKED):
            assert agent.files.find_transcripts(sid)
            lease = agent.ctx.api.state(NAME, sid)["lease"]
            assert (lease["state"], lease.get("host")) == ("held", "agent-1")
        # A second restore finds the local copy of the base.
        restore(agent.ctx, agent.files, FORKED, agent.workspace)
    finally:
        agent.ctx.state.close()


def test_a_lost_lease_keeps_the_copy_that_a_session_depends_on(
    laptop: Host, server: Server, tmp_path: Path
) -> None:
    local_session(laptop, BASE, {"type": "prompt", "text": "a"})
    local_session(laptop, FORKED, {"type": "base", "session": BASE})
    agent = make_host(server, tmp_path, "agent", "agent-1")
    try:
        restore(agent.ctx, agent.files, BASE, agent.workspace, steal=True)
    finally:
        agent.ctx.state.close()
    refresh_states(laptop.ctx, laptop.files)
    assert laptop.files.find_transcripts(BASE)
    [notice] = laptop.ctx.state.take_notices(NAME, BASE)
    assert f"read its files: {FORKED}" in notice


def test_the_launcher_restores_held_sessions(laptop: Host) -> None:
    sid = launched(laptop)
    laptop.driver.stop(sid, laptop.driver.live()[sid])
    laptop.ticker.tick()
    data = laptop.files.log_path(sid).read_bytes()
    # The host loses its copy, and keeps the lease.
    laptop.files.log_path(sid).unlink()
    laptop.driver.resume_held = True
    laptop.ticker.restore()
    assert laptop.files.log_path(sid).read_bytes() == data


def test_the_tick_installs_the_plugin(laptop: Host) -> None:
    hctx = harness_context(laptop.cfg, HARNESS)
    integration = require(HARNESS, "integration", HARNESS.integration)(hctx)
    ticker = Ticker(laptop.driver, integration, lambda: "9.9")
    ticker.tick()
    assert laptop.driver.plugin_active
    assert (laptop.files.root / "plugin-version").read_text() == "9.9"


def test_the_current_session(laptop: Host) -> None:
    sid = launched(laptop)
    found = registry.current({"FAKE_SESSION_ID": sid})
    assert found is not None
    harness, current = found
    assert (harness.name, current.session_id) == (NAME, sid)
    assert cli.harness_of(laptop.ctx.api, sid) == NAME


@pytest.mark.parametrize("ran", [True, False])
def test_a_failed_start_counts_toward_the_cap_if_it_ran(
    laptop: Host, monkeypatch: pytest.MonkeyPatch, ran: bool
) -> None:
    tried: list[str] = []

    def fail(item: Any, workspace: str, launch_id: str | None) -> Started:
        tried.append(str(launch_id))
        return Started(reason="it failed", ran=ran)

    monkeypatch.setattr(laptop.driver, "launch", fail)
    laptop.driver.max_sessions = 1
    lids = [
        laptop.ctx.api.launch(
            NAME, {"host": "laptop", "prompt": "hi", "workspace": laptop.workspace}
        )["launch"]
        for _ in range(2)
    ]
    held = laptop.ticker.launch_pending()
    assert tried == (lids[:1] if ran else lids)
    assert held is ran
    assert laptop.ctx.api.get_launch(NAME, lids[0])["reason"] == "it failed"
