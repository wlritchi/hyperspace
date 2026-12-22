"""A fake harness whose sessions run elsewhere and that has no hooks (see
"Proof of the boundary" in the observed sessions spec). The end-to-end tests
of `test_e2e_observed_sessions.py` run the core with it, through
`registry.use`.

The "service" is a directory that the tests write, in the setting `home`
(`HYPERSPACE_FAKE_OBSERVED_HOME`):

- `service/<id>.json`: the state of a session on the service. `state` is
  `idle`, `running` or `asking`. `records` are the records of its log (as in
  the fake harness). `ended` is the note of an end in the service, or null.
  `close` is what `close` gives: a reason, null, or `"raise"`.
- `sessions/<id>.jsonl`: the mirror of the log, that the driver appends to.
- `closes.jsonl`: one line for each call of `close`.

A test with two hosts gives each host its own directory, and writes the
same service state into each (see "The host of a mirror" in the spec).
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from harness_fake import FakeFiles
from hyperspace_client.harness_api import (
    API_VERSION,
    AttachCommand,
    AttachWords,
    DriverOptions,
    Harness,
    HarnessContext,
    HookEvent,
    HookKind,
    Live,
    LocalSession,
    NewStart,
    Setting,
    Settled,
    Started,
    TickKit,
    follows,
)
from hyperspace_client.state import State
from hyperspace_client.sync import Context
from hyperspace_protocol import Launch, LaunchRequest, UnclosedSession

NAME = "fake-observed"
NO_RESTORE = "fake-observed sessions run on the fake service; they cannot move"
# The states of the service in which a run is in progress.
_RUNNING = ("running", "asking")


def service_path(root: Path, sid: str) -> Path:
    return root / "service" / f"{sid}.json"


def read_service(root: Path, sid: str) -> dict[str, Any]:
    return json.loads(service_path(root, sid).read_text())


def write_service(root: Path, sid: str, **changes: Any) -> None:
    """Change the state of a session on the service, as the service does."""
    path = service_path(root, sid)
    old: dict[str, Any] = (
        json.loads(path.read_text())
        if path.is_file()
        else {"state": "idle", "records": [], "ended": None, "close": None}
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**old, **changes}))


def add_records(root: Path, sid: str, *records: dict[str, Any], **changes: Any) -> None:
    old = read_service(root, sid)["records"]
    write_service(root, sid, records=[*old, *records], **changes)


@dataclass
class ObservedDriver:
    ctx: Context
    files: FakeFiles
    workspace: str
    interval: int = 60
    stay: bool = False
    resume_held: bool = False
    launches: bool | Literal["own"] = True
    max_sessions: int = 8
    idle_stop: float = 0
    plugin_active: bool = False
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    # The state of each session on the service at the last tick.
    _seen: dict[str, str] = field(default_factory=dict[str, str])
    _ended: set[str] = field(default_factory=set[str])

    @property
    def harness(self) -> str:
        return NAME

    @property
    def config_dir(self) -> Path:
        return self.files.root

    @property
    def restorer(self) -> None:
        return None

    def context(self) -> Context:
        return self.ctx

    def _service(self, state: State) -> dict[str, dict[str, Any]]:
        """The sessions on the service that this host follows. `state` is
        the state of the current thread."""
        found = sorted((self.files.root / "service").glob("*.json"))
        return {
            p.stem: json.loads(p.read_text())
            for p in found
            if follows(state, NAME, p.stem, self.ctx.host)
        }

    def _live(self, state: State) -> dict[str, Live]:
        return {
            sid: Live(None, True, sid)
            for sid, s in self._service(state).items()
            if s["state"] in _RUNNING
        }

    def live(self) -> dict[str, Live]:
        return self._live(self.ctx.state)

    def processes(self) -> int:
        return 0

    def unclosed(self) -> list[UnclosedSession]:
        return []

    def _mirror(self, sid: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Append the new records of the service to the mirror. Return
        them."""
        path = self.files.log_path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        have = len(path.read_text().splitlines()) if path.is_file() else 0
        new = records[have:]
        if new:
            with path.open("a") as f:
                f.writelines(json.dumps(r) + "\n" for r in new)
        return new

    def maintain(self, live: Mapping[str, Live], kit: TickKit, /) -> None:
        for sid, service in self._service(self.ctx.state).items():
            session = LocalSession(NAME, sid, self.files.log_path(sid))
            new = self._mirror(sid, service["records"])
            if new:
                kit.sync(session)
            old, state = self._seen.get(sid, "idle"), service["state"]
            self._seen[sid] = state
            prompts = [r for r in new if r.get("type") == "prompt"]
            by_user = bool(prompts[-1].get("by_user", True)) if prompts else True
            text = str(prompts[-1].get("text", "")) if prompts else None

            kinds: list[HookKind] = []
            if old not in _RUNNING and (state in _RUNNING or prompts):
                kinds.append("TurnStart")
                if state not in _RUNNING:
                    # A turn that started and ended between two ticks.
                    kinds.append("TurnEnd")
            if old != "asking" and state == "asking":
                kinds.append("AskStart")
            if old == "asking" and state == "running":
                kinds.append("AskEnd")
            if old in _RUNNING and state not in _RUNNING:
                kinds.append("TurnEnd")
            for kind in kinds:
                kit.status(
                    HookEvent(
                        kind,
                        kind,
                        session,
                        by_user=by_user,
                        prompt=text if kind == "TurnStart" else None,
                        ask="question" if kind == "AskStart" else None,
                    )
                )
            if service["ended"] and sid not in self._ended:
                self._ended.add(sid)
                kit.end(session, service["ended"])

    def idle_since(self, session_id: str, live: Live, /) -> float | None:
        return None

    def stop(self, session_id: str, live: Live, /) -> None:
        pass

    def resume(
        self, session_id: str, prompt: str | None, home: str | None = None, /
    ) -> bool:
        record = {"type": "prompt", "text": prompt or "", "by_user": False}
        add_records(self.files.root, session_id, record, state="running")
        return True

    def launch(
        self, item: Launch | LaunchRequest, workspace: str, launch_id: str | None, /
    ) -> Started:
        sid = str(uuid.uuid4())
        records = [
            {"type": "start", "cwd": workspace},
            {"type": "prompt", "text": item.get("prompt") or ""},
        ]
        write_service(self.files.root, sid, state="running", records=records)
        return Started(sid, handle=sid)

    def started(self, session_id: str, /) -> None:
        pass

    def local(self, state: State, /) -> dict[str, Live]:
        return self._live(state)

    def local_copies(self) -> set[str]:
        return set()

    def resume_attach(self, session_id: str, home: str | None, /) -> Live | str | None:
        return "the fake service has no attach"

    def attach_argv(self, session_id: str | None, live: Live, /) -> AttachCommand:
        return AttachCommand(["true"], "the fake service")

    def start_new(self, workspace: str, /) -> NewStart:
        return NewStart(reason="the fake service has no attach")

    def settle(
        self, live: Live | None, session_id: str | None = None, new: bool = False, /
    ) -> Settled:
        return Settled(session_id)


@dataclass
class ObservedPart:
    files: FakeFiles
    close_job: Callable[[Context, str], None] | None = None
    close: Callable[[Context, str, float], str | None] | None = field(init=False)
    config_dir: Path = field(init=False)

    def __post_init__(self) -> None:
        self.config_dir = self.files.root
        self.close = self._close

    def _close(self, ctx: Context, session_id: str, timeout: float) -> str | None:
        with (self.files.root / "closes.jsonl").open("a") as f:
            f.write(json.dumps({"session": session_id, "timeout": timeout}) + "\n")
        answer = read_service(self.files.root, session_id)["close"]
        if answer == "raise":
            raise RuntimeError("the fake service is down")
        return answer

    def unavailable(self) -> str | None:
        return None if self.files.root.is_dir() else f"no directory {self.files.root}"

    def direct_unavailable(self) -> str | None:
        return None

    def make(self, ctx: Context, options: DriverOptions) -> ObservedDriver:
        files = FakeFiles(self.files.root, harness=NAME)
        driver = ObservedDriver(Context(ctx.api, ctx.state, files, ctx.host), files, "")
        driver.workspace = options.workspace
        driver.stay = options.stay
        if options.launches is not None:
            driver.launches = options.launches
        if options.max_sessions is not None:
            driver.max_sessions = options.max_sessions
        return driver

    def heartbeat(self, ctx: Context, session_id: str, event: str) -> None:
        pass


def closes(root: Path) -> list[dict[str, Any]]:
    path = root / "closes.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _files(hctx: HarnessContext) -> FakeFiles:
    return FakeFiles(Path(hctx.settings["home"]).expanduser(), harness=NAME)


HARNESS = Harness(
    api_version=API_VERSION,
    name=NAME,
    display_name="Fake Observed",
    files=_files,
    settings=(Setting("home", "text", "~/.fake-observed"),),
    noun="fake-observed",
    attach_words=AttachWords(running="running remotely", moves=False),
    driver=lambda hctx: ObservedPart(_files(hctx)),
    no_restore=NO_RESTORE,
)
