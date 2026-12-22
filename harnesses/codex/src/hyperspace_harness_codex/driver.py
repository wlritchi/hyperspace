"""The `driver` part of the Codex plugin. See "Driver" in "The Codex plugin"
of the harness plugins spec.

Codex keeps the sessions in its daemon (X-7). The driver starts the daemon,
and starts and resumes threads over RPC (X-9, X-13). The attach command is
the Codex TUI, which connects to the daemon. A thread is live on this host
while a process holds the lock of its writer lock file (X-11). No RPC
unloads a thread: the daemon unloads it 60 seconds after its last client
leaves (X-12). Thus the driver has no idle stop.

`attach --new` runs `codex -C <workspace>`. The TUI makes the thread, and
Codex writes its rollout only at the first message (X-23), so the driver
finds the new thread when the attach ends.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from hyperspace_client.harness_api import (
    AttachCommand,
    ConfigError,
    DriverOptions,
    HarnessContext,
    Live,
    LocalSession,
    NewStart,
    Restorer,
    Settled,
    Started,
    TickKit,
    child_env,
    holders,
    locks_unavailable,
    session_vars,
    start_refusal,
)
from hyperspace_harness_codex import rollout, rpc
from hyperspace_harness_codex.files import NAME, CodexFiles, default_home

if TYPE_CHECKING:
    from hyperspace_client.state import State
    from hyperspace_client.sync import Context
    from hyperspace_protocol import Launch, LaunchRequest, UnclosedSession

log = logging.getLogger("hyperspace")

LOCKS = Path("/proc/locks")
# The writer lock file of each loaded thread, in `CODEX_HOME` (X-11).
LOCK_DIR = "thread-writer-locks"
# The pid file of the daemon, in `CODEX_HOME`.
DAEMON_PID = Path("app-server-daemon") / "daemon.pid"
# The longest wait for the daemon to load a resumed thread.
START_TIMEOUT = 120.0
_POLL = 0.5
_TIMEOUT = 120.0
# The same limits as the built-in drivers (see "Wake" in the wake spec): at
# most this many resumes of one thread in RESUME_WINDOW seconds, and the
# default cap on loaded threads.
MAX_RESUMES = 5
RESUME_WINDOW = 3600.0
MAX_SESSIONS = 10
# The prefix of the handle of a new TUI of `attach --new`.
NEW_PREFIX = "new-"
# A thread of `attach --new` can have an id from up to this many seconds
# before `start_new`, because the clocks of the processes can differ.
_SKEW = 5.0

# The options of the Codex TUI (0.177.4) that the driver sets itself, that
# make the TUI not use the daemon (X-7), or that select a different
# session.
_OWNS_LONG = frozenset(
    {
        "--cd",
        "--no-daemon",
        "--profile",
        "--config",
        "--strict-config",
        "--dangerously-bypass-hook-trust",
        "--remote",
        "--remote-auth-token-env",
        "--cloud",
        "--env",
        "--oss",
        "--local-provider",
        "--last",
        "--all",
        "--include-non-interactive",
    }
)
_OWNS_SHORT = frozenset({"-C", "-p", "-c"})
_SUBCOMMANDS = frozenset({"resume", "fork", "exec", "e"})


def check_args(value: object, name: str = "args") -> list[str]:
    """The extra options of the Codex TUI: a list of strings with no option
    that the driver sets itself, or that turns the daemon off."""
    if not isinstance(value, list) or not all(
        isinstance(a, str) and a and "\0" not in a for a in value
    ):
        raise ConfigError(f"{name} must be a list of non-empty strings")
    args = cast(list[str], value)
    for arg in args:
        if (
            arg == "--"
            or arg in _SUBCOMMANDS
            or arg.split("=", 1)[0] in _OWNS_LONG
            or (not arg.startswith("--") and arg[:2] in _OWNS_SHORT)
        ):
            raise ConfigError(f"{name} cannot contain {arg}")
    return args


# The sysctl names of macOS (<sys/sysctl.h>): CTL_KERN, KERN_ARGMAX and
# KERN_PROCARGS2.
_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROCARGS2 = 49


def process_environ(pid: int) -> list[bytes] | None:
    """The environment of a process of the same user, as `NAME=value`
    items, or None if it cannot be read. On Linux it comes from
    /proc/<pid>/environ, and on macOS from the KERN_PROCARGS2 sysctl."""
    if sys.platform == "darwin":
        data = _procargs(pid)
        return None if data is None else procargs_environ(data)
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    return [item for item in raw.split(b"\0") if item]


def _procargs(pid: int) -> bytes | None:
    """The KERN_PROCARGS2 data of a process (macOS), or None."""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        sysctl = libc.sysctl
    except (OSError, AttributeError):
        return None
    sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    sysctl.restype = ctypes.c_int
    argmax = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(argmax))
    mib = (ctypes.c_int * 2)(_CTL_KERN, _KERN_ARGMAX)
    if sysctl(mib, 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0:
        return None
    buffer = ctypes.create_string_buffer(argmax.value)
    size = ctypes.c_size_t(argmax.value)
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
    if sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
        return None
    return buffer.raw[: size.value]


def procargs_environ(data: bytes) -> list[bytes] | None:
    """The environment in KERN_PROCARGS2 data: the argument count (an int),
    the executable path, NUL bytes, the arguments, then the environment. An
    empty string ends the environment. None if the data is not complete."""
    if len(data) < 4:
        return None
    argc = int.from_bytes(data[:4], sys.byteorder)
    rest = data[4:]
    end = rest.find(b"\0")
    if end < 0:
        return None
    while end < len(rest) and rest[end] == 0:
        end += 1
    items = rest[end:].split(b"\0")
    if len(items) <= argc:
        return None
    environ: list[bytes] = []
    for item in items[argc:]:
        if not item:
            break
        environ.append(item)
    return environ


def daemon_env(home: Path) -> dict[str, str]:
    """The environment of a Codex process of the plugin, with no session
    variables (X-8)."""
    return child_env({"CODEX_HOME": str(home)})


def start_daemon(bin: str, home: Path) -> str | None:
    """Start the daemon of the Codex home, if it does not run. Return the
    status that Codex prints (X-24). Raise OSError if it does not start."""
    try:
        done = subprocess.run(
            [bin, "app-server", "daemon", "start"],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            env=daemon_env(home),
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"codex app-server daemon start: {exc}") from None
    if done.returncode != 0:
        out = (done.stderr or done.stdout).strip().splitlines()
        raise OSError(
            f"codex app-server daemon start: {out[-1] if out else done.returncode}"
        )
    lines = done.stdout.strip().splitlines()
    try:
        status = json.loads(lines[-1]).get("status") if lines else None
    except ValueError:
        return None
    return status if isinstance(status, str) else None


def program(bin: str, home: Path) -> list[str]:
    """The start of a command of the Codex TUI that the user runs. It runs
    with the environment of the user, so it names the Codex home `home` if
    that is not the home of the environment."""
    if home == default_home():
        return [bin]
    return ["env", f"CODEX_HOME={home}", bin]


def uuid7_time(thread: str) -> float | None:
    """The time in a thread id, in seconds since the epoch, if the id is a
    UUID of version 7. The ids of Codex 0.177.4 are."""
    try:
        found = uuid.UUID(thread)
    except ValueError:
        return None
    if found.version != 7:
        return None
    return (found.int >> 80) / 1000.0


@dataclass(frozen=True)
class _New:
    """A TUI of `attach --new`: its workspace, the time of its start, and
    the threads that existed then."""

    workspace: str
    since: float
    before: frozenset[str]


@dataclass
class CodexDriver:
    ctx: Context
    files: CodexFiles
    bin: str
    interval: int
    args: list[str] = field(default_factory=list[str])
    stay: bool = False
    resume_held: bool = False
    launches: bool | Literal["own"] = True
    max_sessions: int = MAX_SESSIONS
    # The daemon unloads idle threads itself (X-12).
    idle_stop: float = 0
    workspace: str = ""
    plugin_active: bool = False
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    locks: Path = LOCKS
    _resumes: dict[str, deque[float]] = field(default_factory=dict[str, deque[float]])
    _limited: set[str] = field(default_factory=set[str])
    # The workspace of each thread that `resume_attach` resumed.
    _homes: dict[str, str] = field(default_factory=dict[str, str])
    _news: dict[str, _New] = field(default_factory=dict[str, _New])
    # The daemons whose environment the driver checked.
    _checked: set[int] = field(default_factory=set[int])

    @property
    def harness(self) -> str:
        return NAME

    @property
    def home(self) -> Path:
        return self.files.home

    @property
    def config_dir(self) -> Path:
        return self.home

    @property
    def restorer(self) -> Restorer:
        return cast(Restorer, self.files)

    def context(self) -> Context:
        return self.ctx

    def connect(self) -> rpc.Client:
        return rpc.connect(self.home)

    # --- The daemon ------------------------------------------------------------

    def daemon(self) -> None:
        """Start the daemon of the Codex home, if it does not run. Raise
        OSError if it does not start."""
        if start_daemon(self.bin, self.home) == "alreadyRunning":
            self._check_env()

    def daemon_pid(self) -> int | None:
        try:
            pid = json.loads((self.home / DAEMON_PID).read_text()).get("pid")
        except (OSError, ValueError, AttributeError):
            return None
        return pid if isinstance(pid, int) else None

    def _check_env(self) -> None:
        """Log once for each daemon that has the session variables of a
        harness: the commands of the agent in it get them (X-8)."""
        pid = self.daemon_pid()
        if pid is None or pid in self._checked:
            return
        self._checked.add(pid)
        environ = process_environ(pid)
        if environ is None:
            return
        names = {item.split(b"=", 1)[0].decode(errors="replace") for item in environ}
        found = sorted(names & set(session_vars()))
        if found:
            log.warning(
                "codex: the daemon (pid %d) has the variables %s, and the commands "
                "of its agents get them; restart it with `codex app-server daemon "
                "stop` when no turn runs",
                pid,
                ", ".join(found),
            )

    # --- Liveness ----------------------------------------------------------------

    def live(self) -> dict[str, Live]:
        """The threads that a process has loaded. A thread of the daemon is
        managed. A different process that holds the lock, for example a TUI
        with `--no-daemon`, runs in a terminal of the user."""
        try:
            held = holders(self.home / LOCK_DIR, locks=self.locks)
        except OSError as exc:
            log.warning("codex: %s", exc)
            return {}
        daemon = self.daemon_pid()
        return {
            tid: Live(pid, pid == daemon, None)
            for pid, tids in held.items()
            for tid in tids
        }

    def processes(self) -> int:
        """The number of loaded threads: the cap counts the threads, not
        the processes, because one daemon runs all of them."""
        return len(self.live())

    def unclosed(self) -> list[UnclosedSession]:
        return []

    def maintain(self, live: Mapping[str, Live], kit: TickKit, /) -> None:
        return

    def idle_since(self, session_id: str, live: Live, /) -> float | None:
        return None

    def stop(self, session_id: str, live: Live, /) -> None:
        # No RPC unloads a thread. The core calls `stop` only for an idle
        # thread, and `idle_since` gives none.
        return

    # --- Resumes and launches -------------------------------------------------------

    def _workspace(self, sid: str, home: str | None = None) -> str | None:
        """The directory of a thread: `home`, else the recorded workspace,
        else the working directory of its rollout, if it is a directory
        here."""
        recorded = self.ctx.state.session(NAME, sid).workspace
        logs = self.files.logs(sid)
        first = self.files.first_cwd(LocalSession(NAME, sid, logs[0])) if logs else None
        return next(
            (
                w
                for w in (home, self._homes.get(sid), recorded, first)
                if w and os.path.isabs(w) and os.path.isdir(w)
            ),
            None,
        )

    def _limit(self, sid: str) -> bool:
        """True if the session was resumed too often in the last hour."""
        now = self.clock()
        recent = self._resumes.setdefault(sid, deque[float]())
        while recent and now - recent[0] >= RESUME_WINDOW:
            recent.popleft()
        if len(recent) >= MAX_RESUMES:
            if sid not in self._limited:
                self._limited.add(sid)
                log.error(
                    "%s: resumed %d times in an hour; no resume", sid, len(recent)
                )
            return True
        self._limited.discard(sid)
        recent.append(now)
        return False

    def resume(
        self, session_id: str, prompt: str | None, home: str | None = None, /
    ) -> bool:
        """Load the thread in the daemon, in `home` (the lease workspace) if
        it is here, and start a turn with `prompt` (X-13, X-9)."""
        sid = session_id
        if sid in self.live():
            log.info("%s: not resumed: a process has it loaded", sid)
            return False
        if not self.files.logs(sid):
            log.warning("%s: not resumed: no local rollout", sid)
            return False
        workspace = self._workspace(sid, home)
        if workspace is None:
            log.warning("%s: not resumed: no workspace", sid)
            return False
        if self._limit(sid):
            return False
        try:
            self.daemon()
            with self.connect() as client:
                client.thread_resume(sid, workspace)
                if prompt is not None:
                    client.turn_start(sid, prompt)
        except OSError as exc:
            log.warning("%s: resume failed: %s", sid, exc)
            return False
        deadline = self.clock() + START_TIMEOUT
        while sid not in self.live():
            if self.clock() >= deadline:
                log.warning(
                    "%s: resume failed: not loaded after %.0f s", sid, START_TIMEOUT
                )
                return False
            self.sleep(_POLL)
        log.info("%s: resumed in %s", sid, workspace)
        return True

    def launch(
        self, item: Launch | LaunchRequest, workspace: str, launch_id: str | None, /
    ) -> Started:
        """Start a thread in the daemon, with the model, the effort and the
        name of the launch, and its first turn (X-9)."""
        try:
            self.daemon()
        except FileNotFoundError as exc:
            return Started(reason=str(exc), ran=False)
        except OSError as exc:
            return Started(reason=str(exc))
        params: dict[str, Any] = {"cwd": workspace}
        if item.get("model"):
            params["model"] = item.get("model")
        if item.get("effort"):
            params["config"] = {"model_reasoning_effort": item.get("effort")}
        try:
            with self.connect() as client:
                thread = client.thread_start(params).get("thread")
                tid = thread.get("id") if isinstance(thread, dict) else None
                if not isinstance(tid, str) or not tid:
                    return Started(reason="codex: thread/start gave no thread id")
                name = item.get("name")
                if name:
                    try:
                        client.thread_name_set(tid, name)
                    except rpc.RpcError as exc:
                        log.warning("%s: no name: %s", tid, exc)
                client.turn_start(tid, item.get("prompt", ""))
        except OSError as exc:
            # A thread with no turn has no rollout, and the daemon unloads it.
            return Started(reason=str(exc))
        log.info("%s: started in %s", tid, workspace)
        return Started(tid, handle=tid)

    def started(self, session_id: str, /) -> None:
        return

    # --- Attach ------------------------------------------------------------------

    def local(self, state: State, /) -> dict[str, Live]:
        return self.live()

    def local_copies(self) -> set[str]:
        return set(self.files.scan())

    def resume_attach(self, session_id: str, home: str | None, /) -> Live | str | None:
        """Start the daemon. The TUI of the attach loads the thread."""
        if not self.files.logs(session_id):
            return "no local rollout"
        try:
            self.daemon()
        except OSError as exc:
            return str(exc)
        if home and os.path.isabs(home) and os.path.isdir(home):
            self._homes[session_id] = home
        return Live(None, True, session_id)

    def attach_argv(self, session_id: str | None, live: Live, /) -> AttachCommand:
        if session_id is None:
            new = self._news.get(live.handle or "")
            workspace = new.workspace if new is not None else self.workspace
            argv = [*program(self.bin, self.home), *self.args, "-C", workspace]
            return AttachCommand(argv, "codex")
        argv = [*program(self.bin, self.home), "resume", *self.args]
        workspace = self._workspace(session_id)
        if workspace is not None:
            argv += ["-C", workspace]
        return AttachCommand(
            [*argv, session_id], f"codex resume {session_id[:8]}", in_workspace=True
        )

    def _threads(self) -> set[str]:
        """The threads with a rollout or a writer lock file."""
        found = set(self.files.scan())
        try:
            found |= {
                e.name.removesuffix(".lock")
                for e in os.scandir(self.home / LOCK_DIR)
                if e.name.endswith(".lock")
            }
        except OSError:
            pass
        return found

    def start_new(self, workspace: str, /) -> NewStart:
        """Start the daemon, so that the TUI of the attach uses it. The TUI
        makes the thread."""
        reason = start_refusal(self, workspace, None)
        if reason is not None:
            return NewStart(reason=reason)
        try:
            self.daemon()
        except OSError as exc:
            return NewStart(reason=str(exc))
        handle = NEW_PREFIX + uuid.uuid4().hex[:8]
        new = _New(workspace, self.wall(), frozenset(self._threads()))
        self._news[handle] = new
        return NewStart(
            Live(None, True, handle),
            handle=handle,
            find_session=lambda state: self._new_thread(new, state),
        )

    def _new_thread(self, new: _New, state: State) -> str | None:
        """The first thread with a rollout that the TUI of `new` made: a
        thread of the workspace that is not a subagent, and that is not a
        launch, from after the start."""
        found: list[tuple[float, str]] = []
        for tid, logs in self.files.scan().items():
            made = uuid7_time(tid)
            if tid in new.before or (made is not None and made < new.since - _SKEW):
                continue
            meta = self.files.first_meta(logs[0])
            if meta is None or meta.get("cwd") != new.workspace:
                continue
            if rollout.parent(meta) is not None:
                continue
            links = state.session(NAME, tid).metadata.get("links") or {}
            if links.get("launch"):
                continue
            found.append((made if made is not None else 0.0, tid))
        return min(found)[1] if found else None

    def settle(
        self, live: Live | None, session_id: str | None = None, new: bool = False, /
    ) -> Settled:
        """After `attach --new`, give the new thread. A TUI that got no
        message made no rollout, and the daemon unloads its thread."""
        if live is None:
            return Settled()
        started = self._news.pop(live.handle or "", None) if new else None
        if started is None:
            return Settled(session_id)
        sid = self._new_thread(started, self.ctx.state)
        if sid is None:
            return Settled(stopped=True)
        return Settled(sid)


class DriverPart:
    """The driver part: the threads of the daemon of the Codex home."""

    def __init__(self, hctx: HarnessContext, home: Path) -> None:
        self.cfg = hctx.config
        self.bin: str = hctx.settings["bin"]
        self.args: list[str] = hctx.settings["args"]
        self.config_dir = home
        self.close_job: Callable[[Context, str], None] | None = None
        self.close: Callable[[Context, str, float], str | None] | None = None

    def unavailable(self, locks: Path = LOCKS) -> str | None:
        if shutil.which(self.bin) is None:
            return f"{self.bin} not on the PATH"
        return locks_unavailable(locks)

    def direct_unavailable(self) -> str | None:
        return self.unavailable()

    def make(self, ctx: Context, options: DriverOptions) -> CodexDriver:
        driver = CodexDriver(
            ctx,
            cast(CodexFiles, ctx.adapter),
            self.bin,
            self.cfg.heartbeat_interval,
            args=self.args,
            stay=options.stay,
            resume_held=options.resume_held,
            workspace=options.workspace,
        )
        if options.max_sessions is not None:
            driver.max_sessions = options.max_sessions
        if options.launches is not None:
            driver.launches = options.launches
        return driver

    def heartbeat(self, ctx: Context, session_id: str, event: str) -> None:
        # The launcher sends the heartbeat of the daemon's threads.
        return
