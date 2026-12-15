# vim: filetype=python
"""The agy driver with a real tmux server on a test socket and a fake `agy`
(`fake_agy.py`), against an in-process server: launches, resumes for wakes,
the refusals, attach of a managed session, the status of an agy session, and
a launcher with more than one driver. The real `agy`, its data directory and
the user's tmux server are never used."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from _hs import Server, make_server
from hyperspace_client import attach, cli, projects
from hyperspace_client.builtin.agy import turns as agy_turns
from hyperspace_client.builtin.agy.adapter import Agy
from hyperspace_client.builtin.agy.driver import (
    NEW_PREFIX,
    NUDGE_ENV,
    AgyDriver,
    Live,
    Settled,
    session_name,
    trust_reason,
)
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode
from hyperspace_client.drivers import Group, Slot
from hyperspace_client.harness_api import Tmux, tmux_config
from hyperspace_client.launch_common import EMPTY_JOB_AGE, RESUME_WAKE, host_lock
from hyperspace_client.state import State
from hyperspace_client.sync import Context, register_host
from hyperspace_client.typeahead import Question, Typeahead
from hyperspace_protocol import SessionSummary

FAKE = str(Path(__file__).resolve().parent / "fake_agy.py")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux"),
]


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(
        tmp_path / "server",
        hosts={
            "laptop": ("laptop", {"append", "read", "grant", "launch"}, "all"),
            "sender": ("sender", {"wake"}, "own"),
        },
    )
    yield s
    s.close()


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "agy"
    path.mkdir()
    # The tmux server keeps the environment of the command that starts it,
    # and the fake agy reads its data directory from it.
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(path))
    return path


@pytest.fixture
def workspace(tmp_path: Path, data: Path) -> str:
    ws = tmp_path / "ws"
    ws.mkdir()
    trust(data, str(ws))
    return str(ws)


@pytest.fixture
def tmux(tmp_path: Path) -> Iterator[Tmux]:
    t = Tmux(
        tmux_config(tmp_path / "config", tmp_path / "state"),
        f"hs-{uuid.uuid4().hex[:12]}",
    )
    yield t
    subprocess.run(
        ["tmux", "-L", t.socket, "kill-server"], check=False, capture_output=True
    )


@pytest.fixture
def ctx(server: Server, tmp_path: Path, data: Path) -> Iterator[Context]:
    c = Context(
        api=server.api("laptop"),
        state=State(tmp_path / "state"),
        adapter=Agy(data, agy=FAKE),
        host="laptop",
    )
    register_host(c, force=True)
    yield c
    c.state.close()


@pytest.fixture
def driver(ctx: Context, data: Path, tmux: Tmux, workspace: str) -> AgyDriver:
    return AgyDriver(
        ctx,
        Agy(data, agy=FAKE),
        tmux,
        60,
        stay=True,
        workspace=workspace,
        sleep=lambda s: time.sleep(min(s, 0.1)),
    )


def trust(data: Path, *paths: str) -> None:
    (data / "settings.json").write_text(json.dumps({"trustedWorkspaces": list(paths)}))


def mode(data: Path, name: str) -> None:
    (data / "fake-agy.json").write_text(json.dumps({"mode": name}))


def runs(data: Path) -> list[dict[str, Any]]:
    path = data / "runs.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def wait_for(check: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def launch(ctx: Context, workspace: str, prompt: str = "hello") -> str:
    return ctx.api.launch(
        "agy", {"host": "laptop", "prompt": prompt, "workspace": workspace}
    )["launch"]


def started(ctx: Context, driver: AgyDriver, workspace: str) -> str:
    """A conversation that a launch started. Return its id."""
    lid = launch(ctx, workspace)
    driver.launch_pending()
    item = ctx.api.get_launch("agy", lid)
    assert item["state"] == "started", item
    return item["session"]


def test_launch_takes_the_id_from_the_lock(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    lid = launch(ctx, workspace)
    assert driver.launch_pending() is False
    item = ctx.api.get_launch("agy", lid)
    assert item["state"] == "started"
    sid = item["session"]
    # The tmux session has the id, and its pane is the agy process.
    pid = tmux.sessions()[session_name(sid)]
    live = driver.live()
    assert live[sid].pid == pid and live[sid].managed
    [run] = runs(data)
    assert run["argv"] == ["-i", "hello"]
    assert run["cwd"] == workspace
    assert run["env"][NUDGE_ENV] == "1"
    assert run["env"]["HYPERSPACE_LAUNCH"] == lid
    assert "CLAUDE_CODE_SESSION_ID" not in run["env"]
    # The driver synced the new conversation and linked the launch.
    manifest = ctx.api.manifest("agy", sid)
    assert manifest["metadata"]["workspace"] == workspace
    assert manifest["metadata"]["links"]["launch"] == lid
    assert manifest["metadata"]["harness_version"] == "1.5.22-fake"
    # A tick lists it as live.
    assert driver.tick() == [sid]
    assert ctx.api.state("agy", sid)["liveness"]["state"] == "live"


def test_launch_options(driver: AgyDriver) -> None:
    driver.agy_args = ["--model", "a", "--mode", "auto"]
    argv = driver.launch_argv(
        {"host": "h", "prompt": "p", "model": "b", "effort": "low", "name": "n"}
    )
    assert argv == [FAKE, "--mode", "auto", "--model=b", "--effort=low", "-i", "p"]


def test_untrusted_workspace_fails_with_no_start(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str
) -> None:
    trust(data)
    lid = launch(ctx, workspace)
    driver.launch_pending()
    item = ctx.api.get_launch("agy", lid)
    assert (item["state"], item.get("reason")) == ("failed", trust_reason(workspace))
    # With `-i`, agy runs the first turn behind the trust prompt, so the
    # driver did not start it.
    assert runs(data) == []


def test_trust_prompt_fails_the_launch(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    mode(data, "trust")
    lid = launch(ctx, workspace)
    driver.launch_pending()
    item = ctx.api.get_launch("agy", lid)
    assert (item["state"], item.get("reason")) == ("failed", trust_reason(workspace))
    assert tmux.sessions() == {}
    assert driver.live() == {}


def test_failed_start_fails_the_launch(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str
) -> None:
    mode(data, "exit")
    lid = launch(ctx, workspace)
    driver.launch_pending()
    item = ctx.api.get_launch("agy", lid)
    assert item["state"] == "failed"
    assert item.get("reason", "").startswith("agy exited")


def test_resume_for_a_wake(
    ctx: Context,
    server: Server,
    driver: AgyDriver,
    data: Path,
    workspace: str,
    tmux: Tmux,
) -> None:
    sid = started(ctx, driver, workspace)
    sender = server.api("sender")
    # The user quits agy; the next tick syncs and sends the heartbeat.
    tmux.kill(session_name(sid))
    wait_for(lambda: sid not in driver.live())
    assert driver.tick() == []
    assert sender.wake("agy", {"session": sid})["verdict"] == "waking"
    driver.tick()
    resume = runs(data)[-1]
    assert resume["argv"] == ["--conversation", sid, "-i", RESUME_WAKE]
    assert resume["cwd"] == workspace
    assert resume["env"][NUDGE_ENV] == "1"
    assert "HYPERSPACE_LAUNCH" not in resume["env"]
    assert driver.live()[sid].managed
    assert driver.tick() == [sid]
    assert sender.wake("agy", {"session": sid})["verdict"] == "live"
    # The new turn of the resume is on the server.
    log = data / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
    assert len(log.read_text().splitlines()) == 4
    assert ctx.api.manifest("agy", sid)["metadata"]["record_count"] == 4


def test_no_resume_while_another_process_holds_the_lock(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    sid = started(ctx, driver, workspace)
    tmux.kill(session_name(sid))
    wait_for(lambda: sid not in driver.live())
    # agy in a terminal of the user.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            HOLDER,
            str(data / "presence" / f"{sid}.lock"),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "held\n"
        live = driver.live()
        assert live[sid].pid == holder.pid and not live[sid].managed
        count = len(runs(data))
        assert driver.resume(sid, RESUME_WAKE) is False
        assert len(runs(data)) == count
        # The heartbeat lists it, so a wake is `live`.
        assert driver.tick() == [sid]
    finally:
        holder.kill()
        holder.wait()


def test_resume_that_opens_another_conversation_fails(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    sid = started(ctx, driver, workspace)
    tmux.kill(session_name(sid))
    wait_for(lambda: sid not in driver.live())
    mode(data, "other")
    assert driver.resume(sid, RESUME_WAKE) is False
    assert session_name(sid) not in tmux.sessions()
    wait_for(lambda: driver.live() == {})


def test_no_second_tmux_session(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    sid = started(ctx, driver, workspace)
    tmux.kill(session_name(sid))
    wait_for(lambda: sid not in driver.live())
    # A pane with no presence lock, for example at a prompt of agy.
    tmux.new(session_name(sid), workspace, {}, ["sleep", "60"])
    count = len(runs(data))
    assert driver.resume(sid, RESUME_WAKE) is False
    assert len(runs(data)) == count


def test_attach_a_managed_session_and_resume_a_stopped_one(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    sid = started(ctx, driver, workspace)
    driver.tick()
    ran: list[list[str]] = []

    def run(argv: list[str], cwd: str) -> int:
        ran.append(argv)
        # The real command needs a terminal. Check that its target exists.
        target = argv[argv.index("-t") + 1]
        return subprocess.run(
            ["tmux", "-L", tmux.socket, "has-session", "-t", target], check=False
        ).returncode

    def summaries() -> list[SessionSummary]:
        return list(ctx.api.all_sessions(None, open="1"))

    state = ctx.state
    claude = ClaudeCode(Path(workspace) / "no-claude")
    actions = attach.Actions(
        ctx, claude, None, "claude", workspace, run=run, agy=driver
    )  # type: ignore[arg-type]
    [row] = attach.load_rows(state, claude, "laptop", summaries, None, driver)
    assert (row.harness, row.action, row.local_label()) == (
        "agy",
        attach.ATTACH,
        "in tmux",
    )
    assert actions.do(row) is None
    assert ran[-1][:3] == ["env", "-u", "TMUX"]
    assert ran[-1][-2:] == ["-t", f"={session_name(sid)}"]
    assert ran[-1][ran[-1].index("-L") + 1] == tmux.socket
    # A stopped session resumes with no prompt, and attach does not wait.
    tmux.kill(session_name(sid))
    wait_for(lambda: sid not in driver.live())
    [row] = attach.load_rows(state, claude, "laptop", summaries, None, driver)
    assert (row.action, row.local_label()) == (attach.RESUME, "not running")
    assert actions.do(row) is None
    wait_for(lambda: len(runs(data)) == 2)
    assert runs(data)[-1]["argv"] == ["--conversation", sid]
    wait_for(lambda: sid in driver.live())


def test_status_from_the_agy_session(
    ctx: Context,
    driver: AgyDriver,
    workspace: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = started(ctx, driver, workspace)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", sid)
    assert cli.harness_of(ctx.api, sid, sid) == "agy"
    assert cli.harness_of(ctx.api, sid) == "agy"
    request = cli._request(  # pyright: ignore[reportPrivateUsage]
        "waiting", sid, reason=None, wake="message", note="for a review", by_user=False
    )
    assert request["source_kind"] == "agent"
    event = cli.set_status(ctx, sid, request, "agy")
    assert event is not None and event["status"] == "waiting"
    assert ctx.api.state("agy", sid)["status"]["note"] == "for a review"
    assert cli.tail(ctx.api, sid, 1, "agy").splitlines()[1:] == ["hello", "", "ok"]


PLUGIN = (
    Path(__file__).resolve().parent.parent
    / "client/src/hyperspace_client/builtin/agy/agy_plugin"
)


def hook_runs(data: Path) -> list[dict[str, Any]]:
    path = data / "hooks.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_plugin_hooks_and_idle_stop(
    ctx: Context,
    driver: AgyDriver,
    data: Path,
    workspace: str,
    tmux: Tmux,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fake agy runs the plugin's hook script, and the script runs this
    # client with the state of `ctx` and no server: the test's server is in
    # this process, so the driver's tick sends the status.
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    (xdg / "hyperspace").symlink_to(tmp_path / "state")
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    for name in ("HYPERSPACE_URL", "HYPERSPACE_TOKEN", "HYPERSPACE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HYPERSPACE_LAUNCHER", "off")
    monkeypatch.setenv("HYPERSPACE_CLI", f"{sys.executable} -m hyperspace_client.cli")
    monkeypatch.setenv("FAKE_AGY_PLUGIN", str(PLUGIN))
    sid = started(ctx, driver, workspace)
    wait_for(lambda: len(hook_runs(data)) == 3, timeout=60)
    start, turn, stop = hook_runs(data)
    assert "Hyperspace tracks this session" in start["stdout"]
    assert (turn["stdout"], stop["stdout"]) == ("{}\n", "{}\n")
    pid = driver.live()[sid].pid
    record = agy_turns.load(ctx.state, sid)
    assert record is not None and record.pid == pid
    assert not record.running and record.ended is not None
    driver.tick()
    assert ctx.api.state("agy", sid)["status"]["status"] == "ready"
    # A tmux client keeps the idle TUI.
    name = session_name(sid)
    client = subprocess.Popen(
        ["tmux", "-L", tmux.socket, "-f", str(tmux.config), "-C", "attach-session"]
        + ["-t", f"={name}"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for(lambda: name in tmux.clients())
        driver.wall = lambda: time.time() + 700
        driver.stop_idle(driver.live())
        assert sid in driver.live()
    finally:
        client.terminate()
        client.wait()
    wait_for(lambda: not tmux.clients())
    driver.stop_idle(driver.live())
    wait_for(lambda: sid not in driver.live())


# A process that holds the lock of the presence file in its first argument.
HOLDER = """
import fcntl, sys, time
f = open(sys.argv[1], "a")
fcntl.flock(f, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(60)
"""


class Fake:
    """A driver that records its ticks."""

    def __init__(self, harness: str, live: list[str]) -> None:
        self.harness = harness
        self.live = live
        self.ticks = 0
        self.final = 0

    def tick(self) -> list[str]:
        self.ticks += 1
        return self.live

    def final_heartbeat(self) -> None:
        self.final += 1


def test_group_starts_a_driver_when_it_becomes_available(tmp_path: Path) -> None:
    now = [0.0]
    available: dict[str, str | None] = {"a": None, "b": "b not on the PATH"}
    fakes = {"a": Fake("a", []), "b": Fake("b", [])}

    def slot(name: str) -> Slot:
        return Slot(name, tmp_path / name, lambda: available[name], lambda: fakes[name])

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] >= 500:
            available["b"] = None

    group = Group(
        [slot("a"), slot("b")],
        tmp_path / "state",
        "laptop",
        100,
        1000.0,
        sleep=sleep,
        clock=lambda: now[0],
    )
    try:
        assert group.run(max_ticks=7) == 0
        # `b` started at the check after it became available.
        assert (fakes["a"].ticks, fakes["b"].ticks) == (7, 1)
        assert len(group.locks) == 2
        # With no live session, it stops after the idle time, with a final
        # heartbeat of each driver.
        assert group.run() == 0
        assert (fakes["a"].final, fakes["b"].final) == (1, 1)
    finally:
        group.close()


def test_group_with_no_driver(tmp_path: Path) -> None:
    group = Group(
        [Slot("a", tmp_path / "a", lambda: "missing", lambda: Fake("a", []))],
        tmp_path / "state",
        "laptop",
        100,
        None,
    )
    assert group.run(max_ticks=1) == 1
    group.close()


def test_held_lock(tmp_path: Path) -> None:
    """A driver whose lock another launcher holds does not start."""
    with host_lock(tmp_path / "state", "laptop", tmp_path / "a", stays=True) as held:
        assert held is not None
        group = Group(
            [
                Slot("a", tmp_path / "a", lambda: None, lambda: Fake("a", [])),
                Slot("b", tmp_path / "b", lambda: None, lambda: Fake("b", ["s"])),
            ],
            tmp_path / "state",
            "laptop",
            100,
            None,
            stays=True,
        )
        try:
            # A launcher with --stay does not wait for another launcher with
            # --stay.
            group.check()
            assert [s.harness for s in group.slots if s.driver] == ["b"]
        finally:
            group.close()


# --- New sessions from attach ----------------------------------------------------


def type_line(tmux: Tmux, name: str, text: str) -> None:
    """Type a message into the pane of the tmux session `name`, as a user."""
    base = ["tmux", "-L", tmux.socket, "send-keys", "-t", f"={name}:"]
    subprocess.run([*base, "-l", text], check=True)
    subprocess.run([*base, "Enter"], check=True)


def test_a_new_session_that_gets_a_message_gets_its_name(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    new = driver.start_new(workspace)
    assert new.name is not None and new.name.startswith(NEW_PREFIX)
    assert new.pid is not None
    wait_for(lambda: len(runs(data)) == 1)
    [run] = runs(data)
    assert run["argv"] == [] and run["cwd"] == workspace
    assert run["env"][NUDGE_ENV] == "1"
    # agy has no conversation before the first message (H-2).
    assert driver.live() == {}
    type_line(tmux, new.name, "hello")
    wait_for(lambda: len(driver.live()) == 1)
    [sid] = driver.live()
    wait_for(lambda: driver.adapter.log_path(sid).is_file())
    assert driver.finish(new.pid) == Settled(session=sid)
    assert tmux.sessions() == {session_name(sid): new.pid}
    manifest = ctx.api.manifest("agy", sid)
    assert manifest["metadata"]["workspace"] == workspace
    assert driver.live()[sid].managed


def test_a_new_session_with_no_message_stops(
    driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    new = driver.start_new(workspace)
    assert new.name is not None and new.pid is not None
    wait_for(lambda: len(runs(data)) == 1)
    assert driver.finish(new.pid) == Settled(stopped=True)
    assert tmux.sessions() == {}
    assert not (data / "presence").exists()


def test_a_new_session_with_only_clear_stops(
    driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    new = driver.start_new(workspace)
    assert new.name is not None and new.pid is not None
    # After `/clear`, agy holds a conversation with no log (H-4).
    type_line(tmux, new.name, "/clear")
    wait_for(lambda: len(driver.live()) == 1)
    assert driver.finish(new.pid) == Settled(stopped=True)
    assert tmux.sessions() == {}


def test_a_new_session_whose_agy_exited_syncs(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    new = driver.start_new(workspace)
    assert new.name is not None and new.pid is not None
    type_line(tmux, new.name, "hello")
    wait_for(lambda: len(driver.live()) == 1)
    [sid] = driver.live()
    wait_for(lambda: driver.adapter.log_path(sid).is_file())
    tmux.kill(new.name)
    wait_for(lambda: driver.live() == {})
    assert driver.finish(new.pid) == Settled()
    assert ctx.api.manifest("agy", sid)["files"]


def test_the_tick_stops_only_an_old_empty_new_session(
    driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    now = [time.time()]
    driver.wall = lambda: now[0]
    new = driver.start_new(workspace)
    assert new.name is not None
    driver.tick()
    assert new.name in tmux.sessions()
    now[0] += EMPTY_JOB_AGE
    # A client that is attached keeps it.
    panes = tmux.panes()
    attached = replace(panes[new.name], attached=True)
    assert driver._settle(new.name, attached, EMPTY_JOB_AGE, set(panes)) == Settled()  # pyright: ignore[reportPrivateUsage]
    assert new.name in tmux.sessions()
    driver.tick()
    assert new.name not in tmux.sessions()


def test_the_tick_names_a_new_session_that_got_a_message(
    driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    new = driver.start_new(workspace)
    assert new.name is not None and new.pid is not None
    type_line(tmux, new.name, "hello")
    wait_for(lambda: len(driver.live()) == 1)
    [sid] = driver.live()
    wait_for(lambda: driver.adapter.log_path(sid).is_file())
    assert sid in driver.tick()
    assert tmux.sessions() == {session_name(sid): new.pid}
    # The attach command finds the session by its pid after the rename.
    assert driver.finish(new.pid) == Settled(session=sid)


def test_the_process_cap_counts_a_new_session(
    driver: AgyDriver, workspace: str
) -> None:
    driver.max_sessions = 1
    assert driver.start_new(workspace).pid is not None
    again = driver.start_new(workspace)
    assert again.pid is None and "limit of 1 agy processes" in str(again.reason)


def test_a_new_session_needs_launches(driver: AgyDriver, workspace: str) -> None:
    driver.launches = False
    assert driver.start_new(workspace).reason == "launches are off on this host"


def choose_with(*picks: str) -> Any:
    """A typeahead that presses the keys of `picks`, one string for each
    question. It records the questions and their rows."""
    asked: list[tuple[str, list[str]]] = []
    keys = list(picks)

    def choose(question: Question) -> str | None:
        asked.append((question.title, [c.value for c in question.choices]))
        state = Typeahead(question)
        for key in keys.pop(0):
            if state.press(key):
                return state.result
        raise AssertionError(f"no result for {question.title}")

    choose.asked = asked  # type: ignore[attr-defined]
    return choose


def test_attach_new_asks_for_the_harness_and_starts_agy(
    ctx: Context, driver: AgyDriver, data: Path, workspace: str, tmux: Tmux
) -> None:
    def attach_and_type(argv: list[str], cwd: str) -> int:
        # The real command needs a terminal. The user types a message.
        assert argv[:3] == ["env", "-u", "TMUX"]
        name = argv[-1].removeprefix("=")
        type_line(tmux, name, "hello")
        wait_for(lambda: len(driver.live()) == 1)
        [sid] = driver.live()
        wait_for(lambda: driver.adapter.log_path(sid).is_file())
        return 0

    said: list[str] = []
    claude = ClaudeCode(Path(workspace) / "no-claude")
    # The harness question (Down to agy), then the workspace (the current
    # directory).
    choose = choose_with("\x0e\n", "\n")
    actions = attach.Actions(
        ctx,
        claude,
        None,  # type: ignore[arg-type]
        "claude",
        workspace,
        say=said.append,
        choose=choose,
        run=attach_and_type,
        agy=driver,
        harnesses=("claude-code", "agy"),
    )
    message, sid = actions.new(list)
    assert message is None and sid is not None
    assert choose.asked[0] == ("harness of the new session", ["claude-code", "agy"])
    assert tmux.sessions() == {session_name(sid): driver.live()[sid].pid}
    assert ctx.state.get(attach.LAST_HARNESS) == "agy"
    # The last choice is the first row. With no message, agy stops.
    actions.choose = choose = choose_with("\n", "\n")
    actions.run = lambda argv, cwd: 0
    assert actions.new(list) == (None, None)
    assert choose.asked[0] == ("harness of the new session", ["agy", "claude-code"])
    assert "The new session got no message, so agy is stopped." in said
    assert list(tmux.sessions()) == [session_name(sid)]


def type_first_message(driver: AgyDriver, tmux: Tmux, name: str, pid: int) -> str:
    """Type a message into a new agy session, and return the id of its
    conversation."""
    type_line(tmux, name, "hello")
    wait_for(lambda: any(r.pid == pid for r in driver.live().values()))
    [sid] = [s for s, r in driver.live().items() if r.pid == pid]
    wait_for(lambda: driver.adapter.log_path(sid).is_file())
    return sid


def agy_actions(ctx: Context, driver: AgyDriver, workspace: str) -> attach.Actions:
    return attach.Actions(
        ctx,
        ClaudeCode(Path(workspace) / "no-claude"),
        None,  # type: ignore[arg-type]
        "claude",
        workspace,
        say=lambda _: None,
        run=lambda argv, cwd: 0,
        agy=driver,
        harnesses=("agy",),
    )


def project_session(driver: AgyDriver, tmux: Tmux, workspace: str) -> str:
    """A conversation on the server, as the project of a new session."""
    new = driver.start_new(workspace)
    assert new.name is not None and new.pid is not None
    sid = type_first_message(driver, tmux, new.name, new.pid)
    assert driver.finish(new.pid) == Settled(session=sid)
    return sid


def server_project(ctx: Context, sid: str) -> str | None:
    found = ctx.api.state("agy", sid).get("project")
    return found["project"] if found and found["rule"] == "event" else None


def test_a_new_agy_session_gets_its_project_while_the_user_is_attached(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    project = project_session(driver, tmux, workspace)
    during: list[str | None] = []

    def attach_and_type(argv: list[str], cwd: str) -> int:
        name = argv[-1].removeprefix("=")
        sid = type_first_message(driver, tmux, name, tmux.sessions()[name])
        # The tick of the launcher, while the user is attached.
        driver.tick()
        during.append(server_project(ctx, sid))
        return 0

    a = agy_actions(ctx, driver, workspace)
    a.run = attach_and_type
    message, sid = a.new(list, ctx.host, workspace, "agy", project)
    assert message is None and sid is not None
    assert during == [project]
    assert ctx.state.items("process_project:") == []
    assert ctx.state.items("launch_project:") == []


def test_a_new_agy_session_gets_its_project_after_a_failed_attach(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    project = project_session(driver, tmux, workspace)
    typed: list[str] = []

    def attach_type_and_fail(argv: list[str], cwd: str) -> int:
        name = argv[-1].removeprefix("=")
        typed.append(type_first_message(driver, tmux, name, tmux.sessions()[name]))
        return 1

    a = agy_actions(ctx, driver, workspace)
    a.run = attach_type_and_fail
    message, _ = a.new(list, ctx.host, workspace, "agy", project)
    assert message is not None and "exited with status 1" in message
    [sid] = typed
    assert server_project(ctx, sid) == project


def test_a_new_agy_session_with_no_message_leaves_no_project(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    project = project_session(driver, tmux, workspace)
    a = agy_actions(ctx, driver, workspace)
    assert a.new(list, ctx.host, workspace, "agy", project) == (None, None)
    assert ctx.state.items("process_project:") == []
    # A saved project of a process that is gone goes at the next settle.
    projects.save_process_project(ctx.state, "agy", 2**22 + 1, "1", project)
    driver.settle(EMPTY_JOB_AGE)
    assert ctx.state.items("process_project:") == []


def cleared(driver: AgyDriver, tmux: Tmux, name: str, old: str) -> str:
    """Type `/clear` into the pane of `name`, and return the id of the new
    conversation (H-4)."""
    type_line(tmux, name, "/clear")
    wait_for(lambda: list(driver.live()) not in ([], [old]))
    [sid] = driver.live()
    return sid


def test_clear_and_a_message_rename_a_managed_session(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    old = started(ctx, driver, workspace)
    pid = tmux.sessions()[session_name(old)]
    new = cleared(driver, tmux, session_name(old), old)
    assert driver.live()[new] == Live(pid, True, session_name(old))
    type_line(tmux, session_name(old), "hello")
    wait_for(lambda: driver.adapter.log_path(new).is_file())
    assert new in driver.tick()
    assert tmux.sessions() == {session_name(new): pid}
    manifest = ctx.api.manifest("agy", new)
    assert manifest["metadata"]["workspace"] == workspace
    assert manifest["files"]
    # The old conversation can be resumed.
    assert driver.resume(old, RESUME_WAKE) is True
    assert set(driver.live()) == {old, new}
    assert driver.live()[old].tmux_session == session_name(old)


def test_clear_with_no_message_frees_the_name_and_stops_later(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    now = [time.time()]
    driver.wall = lambda: now[0]
    old = started(ctx, driver, workspace)
    pid = tmux.sessions()[session_name(old)]
    new = cleared(driver, tmux, session_name(old), old)
    driver.tick()
    # The tmux session is young, so the tick keeps agy.
    [name] = tmux.sessions()
    assert name.startswith(NEW_PREFIX) and tmux.sessions()[name] == pid
    assert driver.live()[new].tmux_session == name
    assert driver.resume(old, RESUME_WAKE) is True
    # With no client and no message, a later tick stops agy.
    now[0] += EMPTY_JOB_AGE
    driver.tick()
    assert list(tmux.sessions()) == [session_name(old)]
    assert set(driver.live()) == {old}


def test_a_resume_settles_the_name_after_clear(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    old = started(ctx, driver, workspace)
    pid = tmux.sessions()[session_name(old)]
    new = cleared(driver, tmux, session_name(old), old)
    type_line(tmux, session_name(old), "hello")
    wait_for(lambda: driver.adapter.log_path(new).is_file())
    # No tick before the resume.
    assert driver.resume(old, RESUME_WAKE) is True
    assert tmux.sessions()[session_name(new)] == pid
    assert set(driver.live()) == {old, new}


def test_settle_keeps_the_sessions_with_no_clear(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    sid = started(ctx, driver, workspace)
    # A pane with no presence lock, for example at a prompt of agy.
    tmux.new(session_name("other"), workspace, {}, ["sleep", "60"])
    before = tmux.sessions()
    driver.settle(0.0)
    assert tmux.sessions() == before
    assert driver.live()[sid].tmux_session == session_name(sid)


@pytest.mark.parametrize("message", [True, False])
def test_attach_settles_a_managed_session_after_clear(
    ctx: Context,
    driver: AgyDriver,
    workspace: str,
    tmux: Tmux,
    message: bool,
) -> None:
    old = started(ctx, driver, workspace)
    driver.tick()
    found: list[str] = []

    def attach_and_clear(argv: list[str], cwd: str) -> int:
        # The real command needs a terminal. The user types `/clear`.
        name = argv[-1].removeprefix("=")
        found.append(cleared(driver, tmux, name, old))
        if message:
            type_line(tmux, name, "hello")
            wait_for(lambda: driver.adapter.log_path(found[0]).is_file())
        return 0

    def summaries() -> list[SessionSummary]:
        return list(ctx.api.all_sessions(None, open="1"))

    said: list[str] = []
    claude = ClaudeCode(Path(workspace) / "no-claude")
    actions = attach.Actions(
        ctx,
        claude,
        None,  # type: ignore[arg-type]
        "claude",
        workspace,
        say=said.append,
        run=attach_and_clear,
        agy=driver,
    )
    [row] = attach.load_rows(ctx.state, claude, "laptop", summaries, None, driver)
    assert row.action == attach.ATTACH
    assert actions.do(row) is None
    [new] = found
    if message:
        assert list(tmux.sessions()) == [session_name(new)]
        # The list shows the new conversation, and the old one can resume.
        rows = attach.load_rows(ctx.state, claude, "laptop", summaries, None, driver)
        assert {r.session_id: r.action for r in rows} == {
            new: attach.ATTACH,
            old: attach.RESUME,
        }
    else:
        assert tmux.sessions() == {}
        stopped = "The conversation got no message after /clear, so agy is stopped."
        assert stopped in said


def test_attach_uses_the_tmux_session_of_the_pane(
    ctx: Context, driver: AgyDriver, workspace: str, tmux: Tmux
) -> None:
    old = started(ctx, driver, workspace)
    new = cleared(driver, tmux, session_name(old), old)
    type_line(tmux, session_name(old), "hello")
    wait_for(lambda: driver.adapter.log_path(new).is_file())
    driver.sync_changed()
    ran: list[list[str]] = []

    def run(argv: list[str], cwd: str) -> int:
        ran.append(argv)
        return 0

    def summaries() -> list[SessionSummary]:
        return list(ctx.api.all_sessions(None, open="1"))

    claude = ClaudeCode(Path(workspace) / "no-claude")
    actions = attach.Actions(
        ctx, claude, None, "claude", workspace, run=run, agy=driver
    )  # type: ignore[arg-type]
    # No settle before the list: the tmux session has the old name.
    rows = attach.load_rows(ctx.state, claude, "laptop", summaries, None, driver)
    [row] = [r for r in rows if r.session_id == new]
    assert row.action == attach.ATTACH
    assert actions.do(row) is None
    assert ran[-1][-2:] == ["-t", f"={session_name(old)}"]
    # The end of the attach settles the name.
    assert list(tmux.sessions()) == [session_name(new)]
