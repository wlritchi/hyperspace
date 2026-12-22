"""A fake harness plugin with each part (see "Proof of the boundary" in the
harness plugins spec). The end-to-end tests of `test_e2e_harness_fake.py`
run the core with it, through `registry.use`.

The harness program is `program.py`. The files of the harness are in the
setting `home` (`HYPERSPACE_FAKE_HOME`):

- `sessions/<id>.jsonl`: the log of a session, one JSON record a line: a
  start record with the working directory, then prompts and replies.
- `live/<id>.pid`: the pid of the process that runs a session.

The driver starts each process in the background, as `claude --bg` does.
The hook payloads are JSON objects with `event` (`start`, `prompt`, `stop`
or `end`), `session` and `cwd`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from hyperspace_client.api import ApiError
from hyperspace_client.harness_api import (
    API_VERSION,
    AttachCommand,
    AttachWords,
    Current,
    DriverOptions,
    Fork,
    Harness,
    HarnessContext,
    HarnessRestore,
    HookEvent,
    HookKit,
    Live,
    LocalFile,
    LocalSession,
    NewStart,
    Reply,
    Setting,
    Settled,
    Started,
    TickKit,
    Vocabulary,
    aside_path,
    child_env,
)
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer
from hyperspace_protocol import Launch, LaunchRequest, UnclosedSession

NAME = "fake"
LOG = "log.jsonl"
PROGRAM = str(Path(__file__).resolve().parent / "program.py")
SESSION_VAR = "FAKE_SESSION_ID"
# The longest wait for a process to write or remove its pid file.
WAIT = 10.0


def _records(data: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in data.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)  # pyright: ignore[reportUnknownArgumentType]
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait(check: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


# --- Files and restorer ------------------------------------------------------------


@dataclass
class FakeFiles:
    """The adapter and the restorer of the fake harness."""

    root: Path
    harness: str = NAME
    restores_children: bool = False
    stub_reason: str = "the log has no prompt"
    branch_logs: tuple[str, ...] = ()

    def log_path(self, sid: str) -> Path:
        return self.root / "sessions" / f"{sid}.jsonl"

    def pid_path(self, sid: str) -> Path:
        return self.root / "live" / f"{sid}.pid"

    def discover(self) -> list[LocalSession]:
        found = sorted((self.root / "sessions").glob("*.jsonl"))
        return [LocalSession(self.harness, p.stem, p) for p in found]

    def session_for_transcript(self, path: Path) -> LocalSession | None:
        if path.suffix != ".jsonl" or path != self.log_path(path.stem):
            return None
        return LocalSession(self.harness, path.stem, path)

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        return [LocalFile(LOG, "log", session.transcript)]

    def read(self, file: LocalFile) -> bytes | None:
        return None

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        return data.rfind(b"\n") + 1

    def activity(self, rel_path: str, data: bytes) -> int:
        return sum(1 for r in _records(data) if r.get("type") in ("prompt", "reply"))

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        meta = dict(metadata)
        for record in _records(data):
            meta["record_count"] = int(meta.get("record_count", 0)) + 1
            if record.get("type") == "prompt" and "title" not in meta:
                meta["title"] = str(record.get("text", ""))
            # The harness reads the log of this session to resume the
            # session of the log (see `depends_on`).
            if record.get("type") == "base":
                found = {*meta.get("depends", []), str(record.get("session"))}
                meta["depends"] = sorted(found)
        return meta

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        return {}

    def first_cwd(self, session: LocalSession) -> str | None:
        records = _records(session.transcript.read_bytes())
        cwd = records[0].get("cwd") if records else None
        return cwd if isinstance(cwd, str) else None

    def is_stub(self, session: LocalSession) -> bool:
        return self.is_stub_data(session.transcript.read_bytes())

    def sync_workspace(self, session_id: str, recorded: str | None) -> str | None:
        return None

    def excerpt(self, transcript: Path) -> str | None:
        replies = [r for r in _records(transcript.read_bytes()) if r["type"] == "reply"]
        return str(replies[-1]["text"]) if replies else None

    def is_running(self, session_id: str) -> bool:
        return session_id in self.live_pids()

    def live_pids(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for path in (self.root / "live").glob("*.pid"):
            try:
                pid = int(path.read_text())
            except (OSError, ValueError):
                continue
            if _alive(pid):
                out[path.stem] = pid
        return out

    def find_transcripts(self, session_id: str) -> list[Path]:
        path = self.log_path(session_id)
        return [path] if path.is_file() else []

    def depends_on(self, metadata: dict[str, Any]) -> list[str]:
        return list(metadata.get("depends", []))

    def main_log(self, paths: Sequence[str]) -> str:
        return LOG

    def other_copies(
        self, session_id: str, target: Path, paths: Sequence[str]
    ) -> list[Path]:
        """Each local copy at a different place than `target`."""
        return [t for t in self.find_transcripts(session_id) if t != target]

    def restore_target(self, session_id: str, workspace: str, main: str) -> Path:
        return self.log_path(session_id)

    def restore_path(self, target: Path, rel_path: str) -> Path | None:
        return target if rel_path == LOG else None

    def is_tool_result(self, rel_path: str) -> bool:
        return False

    def source_tool_results(
        self, config_dir: str, workspace: str, session_id: str
    ) -> str | None:
        return None

    def is_stub_data(self, data: bytes) -> bool:
        return not any(r.get("type") == "prompt" for r in _records(data))

    def prepare_restore(
        self, session_id: str, workspace: str, files: dict[str, bytes], force: bool
    ) -> HarnessRestore | None:
        return None

    def arrival_paths(self, target: Path) -> dict[str, str]:
        return {}

    def after_restore(self, session_id: str, workspace: str) -> None:
        return None

    def resume_argv(self, session_id: str) -> list[str]:
        return [sys.executable, PROGRAM, str(self.root), "run", session_id, "."]

    def fork_path(self, rel_path: str, fork: Fork) -> str:
        return rel_path

    def fork_log(self, rel_path: str, data: bytes, fork: Fork) -> bytes:
        return data

    def fork_metadata(self, source: dict[str, Any]) -> dict[str, Any]:
        return {}

    def server_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in metadata.items() if not k.startswith("_")}

    def transcript_index(self) -> dict[str, list[Path]]:
        return {s.session_id: [s.transcript] for s in self.discover()}

    def local_children(self, session_id: str) -> list[str]:
        return []

    def backup_workspace(self, session: LocalSession, recorded: str | None) -> str:
        return recorded or self.first_cwd(session) or ""

    def prepare_send(self, session_id: str) -> None:
        pass

    def move_aside(self, transcript: Path, state: State) -> list[tuple[Path, Path]]:
        aside = aside_path(transcript, time.time_ns())
        os.rename(transcript, aside)
        state.forget_cursor(transcript)
        return [(transcript, aside)]


# --- Hooks and tail ----------------------------------------------------------------

_KINDS: dict[str, Literal["SessionStart", "TurnStart", "TurnEnd", "SessionEnd"]] = {
    "start": "SessionStart",
    "prompt": "TurnStart",
    "stop": "TurnEnd",
    "end": "SessionEnd",
}


@dataclass
class FakeHooks:
    files: FakeFiles
    resume_event: Literal["SessionStart", "TurnStart"] = "SessionStart"
    sync_cwd: bool = True

    def translate(
        self, payload: dict[str, Any], env: Mapping[str, str], notices: bool
    ) -> list[HookEvent]:
        kind = _KINDS.get(str(payload.get("event")))
        sid = payload.get("session")
        if kind is None or not isinstance(sid, str):
            return []
        session = LocalSession(NAME, sid, self.files.log_path(sid))
        cwd = payload.get("cwd")
        return [
            HookEvent(
                kind,
                str(payload["event"]),
                session,
                cwd=cwd if isinstance(cwd, str) else None,
                source=payload.get("source"),
                prompt=payload.get("prompt"),
            )
        ]

    def render(self, event: HookEvent, reply: Reply) -> str:
        if not reply.context and reply.block is None:
            return ""
        return json.dumps({"context": list(reply.context), "block": reply.block})

    def extra(
        self,
        events: list[HookEvent],
        reply: Reply,
        payload: dict[str, Any],
        kit: HookKit,
    ) -> Reply | None:
        return None

    def start_notice(self, event: HookEvent, state: State, host: str) -> str | None:
        return None


@dataclass
class FakeTail:
    def log(self, paths: Sequence[str]) -> str | None:
        return LOG if LOG in paths else None

    def prompts(self, data: bytes) -> int:
        return sum(1 for r in _records(data) if r.get("type") == "prompt")

    def format_tail(self, data: bytes, turns: int) -> str:
        records = [r for r in _records(data) if r.get("type") in ("prompt", "reply")]
        starts = [i for i, r in enumerate(records) if r["type"] == "prompt"]
        first = starts[-turns] if 0 < turns <= len(starts) else 0
        return "\n".join(str(r.get("text", "")) for r in records[first:])


# --- Integration -------------------------------------------------------------------


@dataclass
class FakeIntegration:
    root: Path

    def install(self, client: str, force: bool) -> str:
        path = self.root / "plugin-version"
        if path.exists() and path.read_text() == client and not force:
            return f"already installed for {client}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(client)
        return f"installed for {client}"

    def check(self, client: str | None) -> bool:
        if client is not None:
            self.install(client, False)
        return (self.root / "plugin-version").exists()


# --- Driver ------------------------------------------------------------------------


@dataclass
class FakeDriver:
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
    # The size of each log at its last sync.
    _synced: dict[str, int] = field(default_factory=dict[str, int])

    @property
    def harness(self) -> str:
        return NAME

    @property
    def config_dir(self) -> Path:
        return self.files.root

    @property
    def restorer(self) -> FakeFiles:
        return self.files

    def context(self) -> Context:
        return self.ctx

    def live(self) -> dict[str, Live]:
        return {
            sid: Live(pid, True, sid) for sid, pid in self.files.live_pids().items()
        }

    def processes(self) -> int:
        return len(self.files.live_pids())

    def unclosed(self) -> list[UnclosedSession]:
        return []

    def maintain(self, live: Mapping[str, Live], kit: TickKit, /) -> None:
        self.sync_changed()

    def sync_changed(self) -> None:
        """Sync each log that changed. The fake program runs no hooks."""
        for session in self.files.discover():
            size = session.transcript.stat().st_size
            if self._synced.get(session.session_id) == size:
                continue
            if self.files.is_stub(session):
                continue
            try:
                Syncer(self.ctx, session, self.files.first_cwd(session) or "").run()
            except ApiError:
                continue
            self._synced[session.session_id] = size

    def idle_since(self, session_id: str, live: Live, /) -> float | None:
        path = self.files.log_path(session_id)
        records = _records(path.read_bytes()) if path.is_file() else []
        if records and records[-1].get("type") == "reply":
            return path.stat().st_mtime
        return None

    def stop(self, session_id: str, live: Live, /) -> None:
        if live.pid is not None:
            os.kill(live.pid, signal.SIGTERM)
        _wait(lambda: session_id not in self.files.live_pids())

    def _run(self, sid: str, cwd: str, prompt: str | None, env: dict[str, str]) -> bool:
        argv = [sys.executable, PROGRAM, str(self.files.root), "run", sid, cwd]
        if prompt is not None:
            argv.append(prompt)
        subprocess.Popen(
            argv,
            cwd=cwd,
            env=child_env(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return _wait(lambda: sid in self.files.live_pids())

    def resume(
        self, session_id: str, prompt: str | None, home: str | None = None, /
    ) -> bool:
        cwd = home if home and os.path.isdir(home) else self.workspace
        return self._run(session_id, cwd, prompt, {})

    def launch(
        self, item: Launch | LaunchRequest, workspace: str, launch_id: str | None, /
    ) -> Started:
        sid = str(uuid.uuid4())
        env = {"HYPERSPACE_LAUNCH": launch_id} if launch_id else {}
        if not self._run(sid, workspace, item.get("prompt") or "", env):
            return Started(reason="the fake program did not start")
        return Started(sid, handle=sid)

    def started(self, session_id: str, /) -> None:
        self.sync_changed()

    def local(self, state: State, /) -> dict[str, Live]:
        return self.live()

    def local_copies(self) -> set[str]:
        return set(self.files.transcript_index())

    def resume_attach(self, session_id: str, home: str | None, /) -> Live | str | None:
        if not self.resume(session_id, None, home):
            return "the fake program did not start"
        return self.live().get(session_id) or "the process exited"

    def attach_argv(self, session_id: str | None, live: Live, /) -> AttachCommand:
        argv = [
            sys.executable,
            PROGRAM,
            str(self.files.root),
            "attach",
            str(live.handle),
        ]
        label = f"fake attach {str(live.handle)[:8]}"
        return AttachCommand(argv, label, in_workspace=session_id is not None)

    def start_new(self, workspace: str, /) -> NewStart:
        sid = str(uuid.uuid4())
        if not self._run(sid, workspace, None, {}):
            return NewStart(reason="the fake program did not start")
        pid = self.files.live_pids()[sid]
        return NewStart(Live(pid, True, sid), session=sid, handle=sid)

    def settle(
        self, live: Live | None, session_id: str | None = None, new: bool = False, /
    ) -> Settled:
        if live is None or not new or session_id is None:
            return Settled(session_id)
        path = self.files.log_path(session_id)
        if path.is_file() and not self.files.is_stub_data(path.read_bytes()):
            self.sync_changed()
            return Settled(session_id)
        self.stop(session_id, live)
        path.unlink(missing_ok=True)
        return Settled(stopped=True)


@dataclass
class FakeDriverPart:
    files: FakeFiles
    close_job: Callable[[Context, str], None] | None = None
    close: Callable[[Context, str, float], str | None] | None = None
    config_dir: Path = field(init=False)

    def __post_init__(self) -> None:
        self.config_dir = self.files.root

    def unavailable(self) -> str | None:
        return None if self.files.root.is_dir() else f"no directory {self.files.root}"

    def direct_unavailable(self) -> str | None:
        return None

    def make(self, ctx: Context, options: DriverOptions) -> FakeDriver:
        driver = FakeDriver(
            replace(ctx, adapter=self.files), self.files, options.workspace
        )
        driver.stay = options.stay
        driver.resume_held = options.resume_held
        if options.launches is not None:
            driver.launches = options.launches
        if options.max_sessions is not None:
            driver.max_sessions = options.max_sessions
        return driver

    def heartbeat(self, ctx: Context, session_id: str, event: str) -> None:
        pass


# --- The harness -------------------------------------------------------------------


def _files(hctx: HarnessContext) -> FakeFiles:
    return FakeFiles(Path(hctx.settings["home"]).expanduser())


def _current(env: Mapping[str, str]) -> Current | None:
    sid = env.get(SESSION_VAR)
    return Current(sid, SESSION_VAR, direct=True) if sid else None


HARNESS = Harness(
    api_version=API_VERSION,
    name=NAME,
    display_name="Fake Harness",
    files=_files,
    settings=(Setting("home", "text", "~/.fake-harness"),),
    noun="fake",
    session_vars=(SESSION_VAR,),
    current_session=_current,
    vocabulary=Vocabulary(
        ask_tool="ask", skill_verb="read", local_events="this process"
    ),
    attach_words=AttachWords(a_session="a fake session"),
    restorer=_files,
    hooks=lambda hctx: FakeHooks(_files(hctx)),
    driver=lambda hctx: FakeDriverPart(_files(hctx)),
    integration=lambda hctx: FakeIntegration(_files(hctx).root),
    tail=lambda hctx: FakeTail(),
)
