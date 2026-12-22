# vim: filetype=python
"""The core with a driver whose sessions run elsewhere and that has no hooks
(see "Proof of the boundary" in the observed sessions spec): the tick kit,
the cap, `close` after `done`, and the refusal of restore, teleport and fork.
The fake service of `harness_fake.observed` is a directory that the tests
write. The syncs that the tick starts run in this process."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from _hs import Server, make_server
from harness_fake import FakeFiles
from harness_fake.observed import (
    HARNESS,
    NAME,
    NO_RESTORE,
    ObservedDriver,
    add_records,
    closes,
    write_service,
)
from hyperspace_client import attach, registry, status
from hyperspace_client import cli as cli_mod
from hyperspace_client.config import Config, harness_context
from hyperspace_client.drivers import Ticker
from hyperspace_client.harness_api import (
    DriverOptions,
    Live,
    LocalSession,
    TickKit,
    require,
)
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_protocol import StatusEvent

HOME_VAR = "HYPERSPACE_FAKE_OBSERVED_HOME"


@dataclass
class Host:
    cfg: Config
    ctx: Context
    files: FakeFiles
    driver: ObservedDriver
    workspace: str
    # The arguments of each `hyperspace` command that the tick started.
    started: list[list[str]] = field(default_factory=list[list[str]])
    ticker: Ticker = field(init=False)

    def __post_init__(self) -> None:
        self.ticker = Ticker(self.driver, start=self.started.append)

    def tick(self, sync: bool = True) -> None:
        self.ticker.tick()
        if sync:
            self.run_syncs()

    def run_syncs(self) -> None:
        """Run the checkpoints that the tick started, as the detached
        processes do."""
        for argv in self.started:
            assert argv[:4] == ["--quiet", "sync", "--checkpoint", "--transcript"]
            session = self.files.session_for_transcript(Path(argv[4]))
            assert session is not None
            Syncer(self.driver.ctx, session, self.workspace).run()
        self.started.clear()

    def status(self, sid: str) -> StatusEvent:
        event = self.ctx.api.state(NAME, sid).get("status")
        assert event is not None
        return event


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(
        tmp_path / "server",
        hosts={
            name: (name, {"append", "read", "grant", "launch"}, "all")
            for name in ("laptop", "desktop")
        },
    )
    yield s
    s.close()


@pytest.fixture(autouse=True)
def observed_registered() -> Iterator[None]:
    registry.use(None)
    found = {h.name: h for h in registry.harnesses()}
    registry.use({**found, NAME: HARNESS})
    yield
    registry.use(None)


def make_host(server: Server, root: Path, name: str) -> Host:
    home = root / "home"
    (home / "service").mkdir(parents=True)
    workspace = root / "ws"
    workspace.mkdir()
    cfg = Config(host=name, state_dir=root / "state", environ={HOME_VAR: str(home)})
    hctx = harness_context(cfg, HARNESS)
    files = HARNESS.files(hctx)
    assert isinstance(files, FakeFiles) and files.root == home
    ctx = Context(server.api(name), State(cfg.state_dir), files, name)
    register_host(ctx, force=True)
    part = require(HARNESS, "driver", HARNESS.driver)(hctx)
    driver = part.make(
        ctx, DriverOptions(workspace=str(workspace), launches=True, max_sessions=1)
    )
    assert isinstance(driver, ObservedDriver)
    return Host(cfg, ctx, files, driver, str(workspace))


@pytest.fixture
def laptop(server: Server, tmp_path: Path) -> Iterator[Host]:
    h = make_host(server, tmp_path, "laptop")
    yield h
    h.ctx.state.close()


@pytest.fixture
def desktop(server: Server, tmp_path: Path) -> Iterator[Host]:
    h = make_host(server, tmp_path / "desktop", "desktop")
    yield h
    h.ctx.state.close()


def new_session(h: Host, sid: str, state: str = "running") -> None:
    records = [
        {"type": "start", "cwd": h.workspace},
        {"type": "prompt", "text": "hello"},
    ]
    write_service(h.files.root, sid, state=state, records=records)


def mark_done(h: Host, sid: str) -> None:
    """An explicit `done` of the user, that the client of this host saw."""
    request: dict[str, Any] = {
        "status": "done",
        "source_kind": "user",
        "explicit": True,
    }
    base = status.seq(h.status(sid))
    record = h.ctx.state.session(NAME, sid)
    assert status.write(h.ctx, NAME, sid, request, base, record) is not None


def test_running_sessions_do_not_fill_the_cap(laptop: Host) -> None:
    api = laptop.ctx.api
    for prompt in ("one", "two"):
        api.launch(NAME, {"host": "laptop", "prompt": prompt})
    # The cap counts the starts of one tick, so the second launch waits for
    # the next tick. The first session runs, but it is not a process on this
    # host.
    assert laptop.ticker.launch_pending() is True
    assert len(laptop.driver.live()) == 1
    assert laptop.ticker.launch_pending() is False
    assert len(laptop.driver.live()) == 2
    assert laptop.driver.processes() == 0


def test_a_change_of_state_gives_one_write(laptop: Host) -> None:
    sid = "s-change"
    new_session(laptop, sid)
    laptop.tick()
    working = laptop.status(sid)
    assert (working["status"], working["source"]["kind"]) == ("working", "hook")
    assert laptop.ctx.api.manifest(NAME, sid)["metadata"]["title"] == "hello"
    # The same state at the next tick gives no write and no sync.
    laptop.tick(sync=False)
    assert laptop.started == []
    assert status.seq(laptop.status(sid)) == status.seq(working)
    add_records(laptop.files.root, sid, {"type": "reply", "text": "hi"}, state="idle")
    laptop.tick()
    ready = laptop.status(sid)
    assert (ready["status"], ready.get("reason")) == ("ready", "idle")
    # The list entry carries the excerpt from the mirror.
    (summary,) = laptop.ctx.api.sessions(harness=NAME, open="1")
    assert summary.get("excerpt") == "hi"


def test_the_status_goes_after_the_first_append(laptop: Host) -> None:
    sid = "s-order"
    new_session(laptop, sid)
    laptop.tick(sync=False)
    path = str(laptop.files.log_path(sid))
    assert laptop.started == [["--quiet", "sync", "--checkpoint", "--transcript", path]]
    queued = laptop.ctx.state.wanted_status(NAME, sid)
    assert queued is not None and queued[0]["base_seq"] == 0
    # The server does not have the session yet: the write stays queued.
    session = laptop.files.session_for_transcript(Path(path))
    assert session is not None
    status.send_wanted(laptop.driver.ctx, session)
    assert laptop.ctx.state.wanted_status(NAME, sid) is not None
    laptop.run_syncs()
    assert laptop.status(sid)["status"] == "working"
    assert laptop.ctx.state.wanted_status(NAME, sid) is None


def test_no_automatic_write_over_an_explicit_done(laptop: Host) -> None:
    sid = "s-done"
    new_session(laptop, sid)
    laptop.tick()
    # A different writer marks the session done. This client does not see it.
    base = status.seq(laptop.status(sid))
    done = laptop.ctx.api.add_status(
        NAME,
        sid,
        {"status": "done", "source_kind": "user", "explicit": True, "base_seq": base},
    )
    write_service(laptop.files.root, sid, state="asking")
    laptop.tick()
    assert status.seq(laptop.status(sid)) == status.seq(done)
    assert laptop.status(sid)["status"] == "done"


def test_a_prompt_between_two_ticks_reopens_a_done_session(laptop: Host) -> None:
    sid = "s-reopen"
    new_session(laptop, sid, state="idle")
    add_records(laptop.files.root, sid, {"type": "reply", "text": "hi"})
    laptop.tick()
    mark_done(laptop, sid)
    # A message, not the user: the session stays done.
    message = {"type": "prompt", "text": "a message", "by_user": False}
    add_records(laptop.files.root, sid, message, {"type": "reply", "text": "ok"})
    laptop.tick()
    assert laptop.status(sid)["status"] == "done"
    # The user: the turn reopens the session, and its end makes it ready.
    prompt = {"type": "prompt", "text": "more", "by_user": True}
    add_records(laptop.files.root, sid, prompt, {"type": "reply", "text": "ok"})
    laptop.tick()
    assert laptop.status(sid)["status"] == "ready"


def test_a_wake_prompt_does_not_reopen(laptop: Host) -> None:
    sid = "s-wake"
    new_session(laptop, sid, state="idle")
    laptop.tick()
    mark_done(laptop, sid)
    wake = {"type": "prompt", "text": "[hyperspace] a wake", "by_user": True}
    add_records(laptop.files.root, sid, wake, state="running")
    laptop.tick()
    assert laptop.status(sid)["status"] == "done"


def test_an_end_in_the_service_writes_an_automatic_done(laptop: Host) -> None:
    sid = "s-end"
    new_session(laptop, sid)
    laptop.tick()
    write_service(laptop.files.root, sid, state="idle", ended="closed  in\nthe UI")
    laptop.tick()
    event = laptop.status(sid)
    assert (event["status"], event["explicit"]) == ("done", False)
    assert event.get("note") == "closed in the UI"
    # Only once for each end.
    laptop.tick(sync=False)
    assert laptop.started == []


@pytest.fixture
def cli_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: Server, laptop: Host
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("HYPERSPACE_URL", "http://127.0.0.1")
    monkeypatch.setenv("HYPERSPACE_TOKEN", "token")
    monkeypatch.setenv("HYPERSPACE_HOST", "laptop")
    monkeypatch.setenv(HOME_VAR, str(laptop.files.root))
    for harness in registry.harnesses():
        for var in harness.session_vars:
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli_mod, "Api", lambda *args, **kwargs: server.api("laptop"))
    monkeypatch.setattr(
        cli_mod,
        "_context",
        lambda cfg, state: Context(
            api=server.api("laptop"), state=state, adapter=laptop.files, host="laptop"
        ),
    )


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize(
    ("answer", "printed"),
    [
        (None, None),
        ("a run is in progress", "s-close: done; not closed: a run is in progress"),
        ("raise", "s-close: done; not closed: RuntimeError: the fake service is down"),
    ],
)
def test_done_calls_close_after_the_write(
    laptop: Host, capsys: pytest.CaptureFixture[str], answer: str | None, printed: str
) -> None:
    sid = "s-close"
    new_session(laptop, sid)
    laptop.tick()
    write_service(laptop.files.root, sid, close=answer)
    assert cli_mod.main(["done", sid, "--by-user", "--note", "finished"]) == 0
    assert laptop.status(sid)["status"] == "done"
    assert closes(laptop.files.root) == [
        {"session": sid, "timeout": cli_mod.CLOSE_TIMEOUT}
    ]
    err = capsys.readouterr().err
    if printed is None:
        assert "not closed" not in err
    else:
        assert printed in err


@pytest.mark.usefixtures("cli_env")
def test_reopen_does_not_call_close(laptop: Host) -> None:
    sid = "s-reopened"
    new_session(laptop, sid)
    laptop.tick()
    mark_done(laptop, sid)
    assert cli_mod.main(["reopen", sid, "--by-user"]) == 0
    assert closes(laptop.files.root) == []


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize("command", [["restore"], ["fork"], ["teleport"]])
def test_restore_teleport_and_fork_print_no_restore(
    laptop: Host, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    sid = "s-stays"
    new_session(laptop, sid)
    laptop.tick()
    assert cli_mod.main([*command, sid]) == 1
    assert f"hyperspace: {NO_RESTORE}" in capsys.readouterr().err


def test_the_tick_starts_the_syncs_also_after_an_error(
    laptop: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = laptop.files.log_path("s-error")
    session = LocalSession(NAME, "s-error", path)

    def maintain(live: Mapping[str, Live], kit: TickKit, /) -> None:
        kit.sync(session)
        kit.sync(session)
        kit.sync(LocalSession("fake", "other", path))
        raise OSError("the fake service is down")

    monkeypatch.setattr(laptop.driver, "maintain", maintain)
    laptop.ticker.tick()
    assert laptop.started == [
        ["--quiet", "sync", "--checkpoint", "--transcript", str(path)]
    ]


def test_one_host_mirrors_a_session_that_no_host_launched(
    server: Server, laptop: Host, desktop: Host
) -> None:
    sid = "s-ui"

    def on_service(*records: dict[str, Any]) -> None:
        """A change on the service, that both hosts see."""
        for h in (laptop, desktop):
            if records:
                add_records(h.files.root, sid, *records)
            else:
                start = {"type": "start", "cwd": "/srv/work"}
                prompt = {"type": "prompt", "text": "hello"}
                write_service(
                    h.files.root, sid, state="running", records=[start, prompt]
                )

    on_service()
    # Both hosts follow the session. The sync of the laptop comes late.
    laptop.tick(sync=False)
    on_service({"type": "reply", "text": "one"})
    desktop.tick()
    # The copy of the laptop is behind the server's, with the same bytes.
    laptop.run_syncs()
    on_service({"type": "reply", "text": "two"})
    desktop.tick()
    laptop.tick()
    assert laptop.ctx.state.session(NAME, sid).lease_host == "desktop"
    # The laptop no longer follows the session: it writes no mirror and no
    # status, and the session is not live on the laptop.
    on_service({"type": "reply", "text": "three"})
    laptop.tick()
    desktop.tick()
    assert sid not in laptop.driver.live()
    assert sid in desktop.driver.live()
    assert "three" not in laptop.files.log_path(sid).read_text()
    assert "three" in desktop.files.log_path(sid).read_text()

    manifest = desktop.ctx.api.manifest(NAME, sid)
    assert manifest["state"]["state"] == "normal"
    assert manifest["state"]["lease"]["host"] == "desktop"
    (entry,) = (f for f in manifest["files"] if f["kind"] == "log")
    assert [g["cause"] for g in entry["generations"]] == ["root"]


def in_thread[T](work: Callable[[State], T], state_dir: Path) -> T:
    """`work` with a state of its own, in a different thread, as `attach`
    reads the list."""
    out: list[T | BaseException] = []

    def run() -> None:
        try:
            with closing(State(state_dir)) as own:
                out.append(work(own))
        except BaseException as exc:  # noqa: BLE001 - the caller raises it again
            out.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    (result,) = out
    if isinstance(result, BaseException):
        raise result
    return result


def follow_elsewhere(h: Host, sid: str, holder: str) -> None:
    """The client of `h` knows that `holder` holds the lease of `sid`."""
    record = h.ctx.state.session(NAME, sid)
    record.lease_host = holder
    h.ctx.state.save_session(record)


def test_local_uses_the_state_of_its_thread(laptop: Host) -> None:
    new_session(laptop, "s-mine")
    new_session(laptop, "s-desktop")
    follow_elsewhere(laptop, "s-desktop", "desktop")

    found = in_thread(laptop.driver.local, laptop.cfg.state_dir)

    assert set(found) == {"s-mine"}
    assert set(laptop.driver.live()) == {"s-mine"}


@dataclass
class SharedLocal(ObservedDriver):
    """A driver whose `local` uses `ctx.state` through `live`."""

    def local(self, state: State, /) -> dict[str, Live]:
        return self.live()


def test_attach_names_a_local_that_uses_ctx_state(laptop: Host) -> None:
    new_session(laptop, "s-mine")
    driver = SharedLocal(laptop.ctx, laptop.files, laptop.workspace)

    def load(own: State) -> list[attach.Row]:
        return attach.load_rows(own, {NAME: driver}, "laptop", list)

    with pytest.raises(RuntimeError, match=rf"^{NAME}: .* use its state argument"):
        in_thread(load, laptop.cfg.state_dir)
    # In the thread of `ctx.state`, the same driver works.
    assert attach.load_rows(laptop.ctx.state, {NAME: driver}, "laptop", list) == []
