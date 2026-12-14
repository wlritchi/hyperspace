"""`hyperspace launcher`: one long-running process for each host.

See "Launcher" in the session status spec, and the launcher options spec.
The SessionStart hook starts a launcher with no option, which stops when no
session has run for a time. At each tick a launcher sends the host's
heartbeat, stops the idle processes of background jobs (see "Idle stop" in
the follow-ups spec), closes the background jobs of `done` sessions, and
resumes held sessions for pending wakes. With `--stay`, it does not stop, and
it acts on launches. With `--resume-held`, it also restores the sessions whose
lease the host holds, and resumes those that need a process. After an upgrade
of the client, the launcher replaces its process with the new version (see "A
new client version" in the session status spec).
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import importlib.metadata
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from hyperspace_client import projects
from hyperspace_client.adapters.claude_code import (
    ClaudeCode,
    Job,
    LocalRun,
    without_option,
)
from hyperspace_client.api import ApiError, NotFound
from hyperspace_client.backfill import RunResult, child_env
from hyperspace_client.reach import Way
from hyperspace_client.state import State
from hyperspace_client.status import clean_note, end_continued, printable
from hyperspace_client.sync import Context, register_host
from hyperspace_client.teleport import TeleportError, back_up, restore_held
from hyperspace_protocol import (
    CAP_LAUNCH,
    CAP_LIVENESS,
    CAP_WAKE,
    MAX_HEARTBEAT_SESSIONS,
    HeartbeatRequest,
    Launch,
    LaunchRequest,
    SessionSummary,
    UnclosedSession,
    ValidationError,
    validate_session_id,
)

log = logging.getLogger("hyperspace")

OFF_ENV = "HYPERSPACE_LAUNCHER"
# The state key of the jobs that `claude rm` refused, by job name. Each
# harness config directory has its own key, with its source id at the end.
UNCLOSED_KEY = "launcher_unclosed"
# The state keys of the jobs that `attach --new` started, until the session
# gets a message or the job goes: `new_job:<source id>:<job name>`.
NEW_JOB_KEY = "new_job"
# A new job with no message is removed after this time, if `attach --new`
# did not remove it (see "Cleanup" in the attach new session spec).
EMPTY_JOB_AGE = 600.0
RM_TIMEOUT = 120.0
# A stopped job whose session is not `done` is checked again after this time,
# or at once when its state.json changes.
RECHECK = 900.0
# `--close-job` waits at most this long for the session's process to stop.
CLOSE_WAIT = 300.0
# The process of a `done` session stops when its turn ended this long ago.
IDLE_STOP = 120.0
# The default idle time before the process of a `ready` session, or of a
# session that waits for a message, stops. It is more than the one hour of
# the prompt cache of Claude Code, so that Claude Code has the time to do its
# own compaction before the cache expires.
IDLE_STOP_OPEN = 65 * 60.0
_POLL = 1.0
# The first message of a session that a runner resumes, by its status.
RESUME_WORKING = (
    "[hyperspace] The runner restarted while you worked. Check the state of "
    "your work, then continue."
)
RESUME_WAITING = (
    "[hyperspace] The runner restarted. Your crons, Monitors and background "
    "tasks stopped. Set them up again if you still need them, then continue "
    "to wait."
)
RESUME_WAKE = "[hyperspace] Messages arrived while this session was stopped."
# `claude --bg` returns when the daemon has the job.
RESUME_TIMEOUT = 120.0
# After `claude --bg` returns, the launcher waits at most this long for the
# job's process to start or to fail. `claude --bg` returns before the process
# starts, so its exit status does not show a failed start.
START_CHECK = 10.0
_START_POLL = 0.5
# At most this many resumes of one session in RESUME_WINDOW seconds, so that a
# session that stops at once is not resumed in a loop.
MAX_RESUMES = 5
RESUME_WINDOW = 3600.0
# The longest wait after a failed job removal, in seconds.
RM_BACKOFF_MAX = 15 * 60
# The default of `max_sessions`.
MAX_SESSIONS = 10
# Claude Code 2.1.301 writes this note when `claude --bg --resume` starts a
# copy under a new id, for example "... so this started a copy as f2b49853."
_COPY_NOTE = re.compile(r"started a copy as ([A-Za-z0-9_-]+)")
# The longest wait between restores of held sessions after failures. The wait
# starts at one tick interval and doubles after each failure.
RESTORE_RETRY_MAX = 3600.0

# With --stay, the launcher waits this long after a start error that can be
# temporary, then tries again. The wait doubles after each error, to at most
# START_RETRY_MAX.
START_RETRY = 5.0
START_RETRY_MAX = 300.0
# The failure reason of a launch from another host, with `launches = "own"`.
FOREIGN_LAUNCH = "the host takes only its own launches"
# httpcore's ProxyError for a refused HTTP CONNECT starts with the status, for
# example "407 Proxy Authentication Required".
_CONNECT_STATUS = re.compile(r"(\d{3})\b")
# A SOCKS ProxyError that refers to authentication: a refused authentication
# method ("Requested USERNAME/PASSWORD from proxy server, but got NO
# ACCEPTABLE METHODS.") or a refused credential ("Invalid username/password").
# A failed SOCKS connect ("Proxy Server could not connect: ...") does not
# refer to authentication.
_SOCKS_AUTH = re.compile(
    r"\b(?:authentication|username|password|methods?)\b", re.IGNORECASE
)

# The read timeout of the launcher's session lists. A tick sends its
# heartbeat first and then lists, so a long wait for a list delays the next
# heartbeat. A heartbeat expires after three intervals.
LIST_TIMEOUT = 30.0

# The most output of `claude --bg` that the launcher reads.
_MAX_OUTPUT = 64 * 1024

DISTRIBUTION = "hyperspace-client"
# The exit code of `Launcher.run` when a new version of the client is
# installed. It is also the exit code of the process if `reexec` fails.
RESTART = 75
# The environment variable with the descriptors of the host locks, separated
# by commas, so that the process that `reexec` starts keeps the locks.
LOCK_FD_ENV = "HYPERSPACE_LAUNCHER_LOCK_FD"
# A launcher with --stay that waits checks the host lock every TAKEOVER_POLL
# seconds.
TAKEOVER_POLL = 1.0
TAKEOVER_TRIES = 20
TAKEOVER_RETRY = 0.05

RunRm = Callable[[list[str]], tuple[int, str]]
Detach = Callable[[list[str]], None]


def off() -> bool:
    """True if `HYPERSPACE_LAUNCHER=off`: no launcher, and no heartbeats."""
    return os.environ.get(OFF_ENV, "").strip().lower() in ("off", "0", "false", "no")


def detach(args: list[str]) -> None:
    """Start the CLI with `args` in its own session, with no terminal or
    pipes, so that it outlives the hook and the harness session."""
    subprocess.Popen(
        [sys.executable, "-m", "hyperspace_client.cli", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def run_rm(argv: list[str]) -> tuple[int, str]:
    """Run `claude rm`. Return its exit code and its output."""
    try:
        done = subprocess.run(
            argv,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=RM_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return done.returncode, done.stderr + done.stdout


def source_id(config_dir: Path) -> str:
    """The id of a harness config directory: the launcher's lock name, the
    heartbeat's source, and the key of the launcher's state."""
    return hashlib.sha256(str(config_dir.resolve()).encode()).hexdigest()[:16]


# Runs `claude --bg`. The last argument is added to the command's environment.
BgRunner = Callable[[list[str], str, float, Mapping[str, str]], RunResult]


def run_bg(
    argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None
) -> RunResult:
    """Run `claude --bg`, with `env` added to its environment. It can start
    the Claude Code daemon, which then keeps the open files of the command
    and runs every background job. So the output goes to a file, not a pipe
    that the daemon keeps open, and a timeout stops only the command, not its
    process group."""
    with tempfile.TemporaryFile("w+", errors="replace") as out:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=child_env(env),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        code: int | None
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            code = None
        out.seek(0)
        return RunResult(code, out.read(_MAX_OUTPUT))


def _lock_path(state_dir: Path, host: str, config_dir: Path) -> Path:
    locks = state_dir / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    return locks / f"launcher--{host}--{source_id(config_dir)}.lock"


def _takeover_path(lock: Path) -> Path:
    # A launcher with --stay holds this lock while it waits for the host lock.
    return lock.with_suffix(".takeover")


def _try_lock(fd: int, operation: int, tries: int = 1) -> bool:
    for attempt in range(tries):
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            if attempt + 1 < tries:
                time.sleep(TAKEOVER_RETRY)
            continue
        return True
    return False


@dataclass(frozen=True)
class Holder:
    """The launcher that holds the host lock, as its lock file tells."""

    pid: int
    # True for a launcher with --stay or --runner. It does not stop for
    # another launcher.
    stays: bool
    max_sessions: int


def _read_holder(path: Path) -> Holder | None:
    try:
        data = json.loads(path.read_text())
        return Holder(
            int(data["pid"]), data["stays"] is True, int(data["max_sessions"])
        )
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _write_holder(fd: int, holder: Holder) -> None:
    data = {
        "pid": holder.pid,
        "stays": holder.stays,
        "max_sessions": holder.max_sessions,
    }
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(data).encode(), 0)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running_limit(state_dir: Path, host: str, config_dir: Path) -> int | None:
    """The `max_sessions` of the launcher that runs for this host and harness
    config directory, or None if no launcher runs."""
    holder = _read_holder(_lock_path(state_dir, host, config_dir))
    if holder is None or holder.pid == os.getpid() or not _pid_alive(holder.pid):
        return None
    return holder.max_sessions


def takeover_waits(state_dir: Path, host: str, config_dir: Path) -> bool:
    """True if a launcher with --stay waits for the host lock."""
    path = _takeover_path(_lock_path(state_dir, host, config_dir))
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        free = _try_lock(fd, fcntl.LOCK_SH)
    finally:
        os.close(fd)
    return not free


def _take_over(fd: int, path: Path) -> int | None:
    """Wait until the launcher without --stay that holds the host lock stops,
    then get the lock. Return the descriptor of the held takeover lock, or
    None if a launcher with --stay holds the host lock or waits for it."""
    request = os.open(_takeover_path(path), os.O_RDWR | os.O_CREAT)
    # `takeover_waits` holds a shared lock for a short time to find a waiting
    # launcher. Try again, so that its check does not stop this launcher.
    if not _try_lock(request, fcntl.LOCK_EX, TAKEOVER_TRIES):
        os.close(request)
        return None
    logged = False
    while not _try_lock(fd, fcntl.LOCK_EX):
        holder = _read_holder(path)
        if holder is not None and holder.stays:
            os.close(request)
            return None
        if not logged:
            log.info("launcher: waiting until the launcher without --stay stops")
            logged = True
        time.sleep(TAKEOVER_POLL)
    return request


@contextmanager
def host_lock(
    state_dir: Path,
    host: str,
    config_dir: Path,
    *,
    stays: bool = False,
    max_sessions: int = MAX_SESSIONS,
) -> Iterator[int | None]:
    """Hold the launcher lock of this host and harness config directory for
    the `with` body. The value is the descriptor of the lock file, or None if
    another launcher holds the lock. With `stays` (--stay or --runner), wait
    for the lock while a launcher without --stay holds it: that launcher
    stops at its next tick. A process that `reexec` started keeps the lock of
    the process before it."""
    path = _lock_path(state_dir, host, config_dir)
    request: int | None = None
    fd = _inherited_lock(path)
    if fd is None:
        fd = os.open(path, os.O_RDWR | os.O_CREAT)
        if not _try_lock(fd, fcntl.LOCK_EX):
            request = _take_over(fd, path) if stays else None
            if request is None:
                os.close(fd)
                yield None
                return
    try:
        # Write the holder before the release of the takeover lock, so that a
        # second launcher with --stay sees this launcher and does not wait.
        _write_holder(fd, Holder(os.getpid(), stays, max_sessions))
        if request is not None:
            os.close(request)
        yield fd
    finally:
        os.close(fd)


def _inherited_lock(path: Path) -> int | None:
    """The descriptor in `LOCK_FD_ENV` of the lock file `path`, if it gets
    the lock. Remove it from the variable, and the variable when it is
    empty, so that no child process gets it."""
    value = os.environ.pop(LOCK_FD_ENV, None)
    if value is None:
        return None
    rest: list[str] = []
    found: int | None = None
    for item in value.split(","):
        try:
            fd = int(item)
            held, here = os.fstat(fd), path.stat()
        except (ValueError, OSError):
            continue
        if found is not None or (held.st_dev, held.st_ino) != (
            here.st_dev,
            here.st_ino,
        ):
            rest.append(item)
            continue
        try:
            # A flock belongs to the open file, so this process gets it at
            # once.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            continue
        os.set_inheritable(fd, False)
        found = fd
    if rest:
        os.environ[LOCK_FD_ENV] = ",".join(rest)
    return found


def drop_inherited_locks() -> None:
    """Close the inherited lock descriptors that no `host_lock` took, for
    example of a harness that is not available after the restart."""
    value = os.environ.pop(LOCK_FD_ENV, None)
    for item in (value or "").split(","):
        try:
            os.close(int(item))
        except (ValueError, OSError):
            continue


def installed_version() -> str | None:
    """The version of the client that is installed now. After an upgrade, it
    is not the version that this process runs."""
    # Without this, `importlib.metadata` can use an old directory listing and
    # not see a new install.
    importlib.invalidate_caches()
    try:
        return importlib.metadata.version(DISTRIBUTION)
    except (importlib.metadata.PackageNotFoundError, OSError):
        return None


def reexec(lock: int | list[int]) -> None:
    """Replace this process with a new start of the same command, so that the
    installed client runs. The new process keeps the host locks, so that no
    other launcher can start between the two. Return only if the start
    failed."""
    locks = [lock] if isinstance(lock, int) else lock
    # `--unlock` can read the keyring, which can ask for a passphrase. The
    # token cache has the token, because each tick reads it.
    argv = [arg for arg in sys.orig_argv if arg != "--unlock"]
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    for fd in locks:
        os.set_inheritable(fd, True)
    os.environ[LOCK_FD_ENV] = ",".join(str(fd) for fd in locks)
    try:
        os.execv(sys.executable, argv)
    except OSError as exc:
        log.warning("launcher: start of the new client version: %s", exc)
    del os.environ[LOCK_FD_ENV]
    for fd in locks:
        os.set_inheritable(fd, False)


def load_unclosed(state: State, adapter: ClaudeCode) -> dict[str, dict[str, Any]]:
    """The jobs of `adapter`'s config directory that the launcher did not
    close: job name to session id, reason, and the mtime of the job's
    state.json at that time. `also` has more session ids for the reason.
    With `recheck`, a check refused the close, and the sweep checks the job
    again; else `claude rm` refused."""
    raw = state.get(_unclosed_key(adapter))
    if raw is None:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return cast(dict[str, dict[str, Any]], value) if isinstance(value, dict) else {}


def save_unclosed(
    state: State, adapter: ClaudeCode, entries: dict[str, dict[str, Any]]
) -> None:
    state.put(_unclosed_key(adapter), json.dumps(entries, sort_keys=True))


def _unclosed_key(adapter: ClaudeCode) -> str:
    return f"{UNCLOSED_KEY}:{source_id(adapter.config_dir)}"


def send_heartbeat(
    ctx: Context,
    adapter: ClaudeCode,
    live: list[str],
    interval: int,
    final: bool = False,
    wakes: bool = False,
    launches: bool = False,
) -> None:
    """Send the heartbeat of `adapter`'s config directory. It includes the
    refused jobs that the launcher recorded, because each heartbeat replaces
    the earlier list of its source."""
    harness = adapter.harness
    request: HeartbeatRequest = {
        "interval": interval,
        "source": source_id(adapter.config_dir),
        "sessions": [
            {"harness": harness, "session_id": sid}
            for sid in live[:MAX_HEARTBEAT_SESSIONS]
        ],
        "harnesses": [harness],
    }
    unclosed: list[UnclosedSession] = [
        {"harness": harness, "session_id": sid, "reason": e["reason"]}
        for e in load_unclosed(ctx.state, adapter).values()
        for sid in [e["session_id"], *e.get("also", [])]
    ]
    if unclosed:
        request["unclosed"] = unclosed[:MAX_HEARTBEAT_SESSIONS]
    if wakes:
        request["wakes"] = True
    if launches:
        request["launches"] = True
    if final:
        request["final"] = True
    ctx.api.heartbeat(request)


def _reason(code: int, output: str) -> str:
    for line in printable(output).splitlines():
        note = clean_note(line)
        if note:
            return note
    return f"claude exited with status {code}"


def queued_reopen(state: State, harness: str, session_id: str) -> bool:
    """True if a status write that is not `done` waits in the queue."""
    queued = state.wanted_status(harness, session_id)
    return queued is not None and queued[0].get("status") != "done"


def _done(ctx: Context, harness: str, sid: str) -> bool:
    if queued_reopen(ctx.state, harness, sid):
        return False
    event = ctx.api.state(harness, sid).get("status")
    return event is not None and event["status"] == "done"


@dataclass(frozen=True)
class NotClosed:
    """Why `close_job` kept a job, for the heartbeat's `unclosed` list."""

    reason: str
    # True if `claude rm` refused: the refusal holds until the job's state
    # changes. Else the sweep checks the job again.
    refused: bool = True


def blocked_reason(job: Job) -> str:
    """Why a job whose session is not beyond doubt stays (see `Job`)."""
    if len(job.candidates) > 1:
        return f"job {job.short} can write more than one session; close it yourself"
    if job.candidates:
        return f"job {job.short} writes another session; close it yourself"
    return f"the session of job {job.short} is not known; close it yourself"


def close_job(
    ctx: Context, adapter: ClaudeCode, job: Job, claude: str, run: RunRm = run_rm
) -> NotClosed | None:
    """Close the background job of a `done` session: back up the session,
    then run `claude rm`. Return why the job stays, or None if it closed or
    if it is not ready to close.

    Only a job whose session is beyond doubt closes (see `Job`). The job
    stays if its session runs, if a sync of its session runs, or if the
    status of the session on the server or in the queue is not `done`. Raise
    `TeleportError` if the server does not have every local byte, and
    `NotFound` if the server does not have the session."""
    harness = adapter.harness
    sid = job.session_id
    if sid is None:
        return NotClosed(blocked_reason(job), refused=False)
    with ctx.state.try_lock(harness, sid) as locked:
        if not locked or adapter.is_running(sid) or not _done(ctx, harness, sid):
            return None
        back_up(ctx, adapter, sid, adapter.find_transcripts(sid), "close")
        # The backup sends a queued status write, which can reopen the
        # session, and a sync of another session can link it to the job's
        # id. Thus check again just before `claude rm`.
        if adapter.is_running(sid) or not _done(ctx, harness, sid):
            return None
        again = adapter.job(job.short, ctx.state.continued_from(harness))
        if again is None:
            return None
        if again.session_id != sid:
            # A job that now writes another known session is not ready: the
            # next sweep decides on the status of that session.
            if again.session_id is not None:
                return None
            return NotClosed(blocked_reason(again), refused=False)
        # Never with --discard-unpushed or --force-remove-worktree: a refusal
        # keeps the work, and the user decides.
        code, output = remove_job(adapter, job, claude, run)
    if code == 0:
        log.info("%s: closed the job %s", sid, job.short)
        return None
    reason = _reason(code, output)
    log.warning("%s: claude rm %s: %s", sid, job.short, reason)
    return NotClosed(reason, refused=not kill_unconfirmed(reason))


def kill_unconfirmed(reason: str) -> bool:
    """True if Claude Code could not confirm that the job stopped."""
    return "the background service may be restarting" in reason


def remove_job(
    adapter: ClaudeCode, job: Job, claude: str, run: RunRm
) -> tuple[int, str]:
    """Retry a failed removal once if the adapter can mark the job stopped."""
    argv = [claude, "rm", job.short]
    code, output = run(argv)
    if code != 0 and adapter.unstick_job(job):
        log.info("%s: marked abandoned job %s stopped", job.own_id, job.short)
        return run(argv)
    return code, output


def try_close(
    ctx: Context, adapter: ClaudeCode, job: Job, claude: str, run: RunRm = run_rm
) -> NotClosed | None:
    """`close_job`. A failed backup, or a session that the server does not
    have, gives a reason that the sweep checks again. It replaces the
    earlier entry of the job, whose session ids can be out of date."""
    try:
        return close_job(ctx, adapter, job, claude, run)
    except NotFound:
        reason = f"the server does not have the session of job {job.short}"
    except TeleportError as exc:
        reason = clean_note(str(exc)) or f"the backup for job {job.short} failed"
    log.info("%s: not closed: %s", job.own_id, reason)
    return NotClosed(reason, refused=False)


def record_refusal(
    state: State, adapter: ClaudeCode, job: Job, reason: str, recheck: bool = False
) -> None:
    """Record why the launcher did not close the job, for the heartbeat. The
    reason is on the job's own id and on each other session that the job can
    write."""
    entry: dict[str, Any] = {
        "session_id": job.own_id,
        "reason": reason,
        "mtime": job.mtime,
    }
    also = [sid for sid in job.candidates if sid != job.own_id]
    if also:
        entry["also"] = also
    if recheck:
        entry["recheck"] = True
    entries = load_unclosed(state, adapter)
    if entries.get(job.short) != entry:
        entries[job.short] = entry
        save_unclosed(state, adapter, entries)


def record(state: State, adapter: ClaudeCode, job: Job, kept: NotClosed) -> None:
    current = adapter.job(job.short, state.continued_from(adapter.harness))
    record_refusal(
        state, adapter, current or job, kept.reason, recheck=not kept.refused
    )


def forget_recheck(state: State, adapter: ClaudeCode, short: str) -> None:
    """Remove the entry of a job that a check, not `claude rm`, kept."""
    entries = load_unclosed(state, adapter)
    if entries.get(short, {}).get("recheck"):
        del entries[short]
        save_unclosed(state, adapter, entries)


def close_after_exit(
    ctx: Context,
    adapter: ClaudeCode,
    short: str,
    claude: str,
    run: RunRm = run_rm,
    wait: float = CLOSE_WAIT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """For the SessionEnd hook of a `done` background job: wait for the
    session's process to stop, then close the job. The launcher's sweep
    covers a job that this misses."""
    job = adapter.job(short, ctx.state.continued_from(adapter.harness))
    if job is None:
        return
    sid = job.session_id
    if sid is None:
        log.info("%s: not closed: %s", job.own_id, blocked_reason(job))
        return
    deadline = clock() + wait
    while adapter.is_running(sid):
        if clock() >= deadline:
            log.info("%s: still runs; the sweep closes it later", sid)
            return
        sleep(_POLL)
    kept = try_close(ctx, adapter, job, claude, run)
    if kept is not None:
        record(ctx.state, adapter, job, kept)


def _proxy_auth_refused(message: str) -> bool:
    """True if a proxy refused the authentication: an HTTP CONNECT 407, or a
    SOCKS refusal of the authentication method or of the credential. The
    configuration must change before a retry can succeed."""
    status = _CONNECT_STATUS.match(message)
    if status is not None:
        return status.group(1) == "407"
    return _SOCKS_AUTH.search(message) is not None


def temporary(exc: Exception) -> bool:
    """True if a request can succeed later with no change: a network error, a
    timeout, an incorrect response from the server, a server error, a rate
    limit, or a proxy error other than a refused proxy authentication. A
    local error, for example a bad credential, an invalid token or URL, or a
    redirect loop, is not temporary."""
    if isinstance(exc, ApiError):
        return exc.status >= 500 or exc.status in (408, 429)
    if isinstance(exc, httpx.ProxyError):
        return not _proxy_auth_refused(str(exc))
    return isinstance(
        exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
    )


def connect(
    ctx: Context,
    retry: bool,
    sleep: Callable[[float], None] | None = None,
    advertised: tuple[str | None, list[Way]] | None = None,
    harnesses: Sequence[str] | None = None,
) -> bool:
    """Register the host. Return True if the server supports liveness. With
    `retry`, wait and try again after a temporary error, for a host that
    starts before the server is available. `advertised` is the client path
    and the ways to reach the host (`reach.advertised`), and `harnesses` the
    harnesses that `attach --new` can start here."""
    client, ways = advertised if advertised is not None else (None, None)
    delay = START_RETRY
    while True:
        try:
            register_host(ctx, client=client, reach=ways, harnesses=harnesses)
            return ctx.api.has_capability(CAP_LIVENESS)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            if not retry or not temporary(exc):
                raise
            log.warning(
                "launcher: start: %s: %s; again in %d s", type(exc).__name__, exc, delay
            )
        (sleep or time.sleep)(delay)
        delay = min(delay * 2, START_RETRY_MAX)


def _copied_key(harness: str, sid: str) -> str:
    """The local state key of a session that a resume copied."""
    return f"resume_copied:{harness}:{sid}"


def needs_process(
    summary: SessionSummary, host: str, running: bool, resume_held: bool = True
) -> str | None:
    """The first message for a held session that needs a process here.
    Every launcher acts on wakes. Only a launcher with `--resume-held` acts on
    the status alone. Never resume a session that is live on any host."""
    state = summary["state"]
    lease = state["lease"]
    if running or lease["state"] != "held" or lease.get("host") != host:
        return None
    live = state.get("liveness")
    if live is not None and live["state"] == "live":
        # `running` does not show a copy on another host, or on this host in
        # another config directory. A resume would make a second copy.
        return None
    event = state.get("status")
    if event is not None and event["status"] == "done":
        return None
    message: str | None = None
    if resume_held and event is not None:
        if event["status"] == "working":
            message = RESUME_WORKING
        elif event["status"] == "waiting" and event.get("wake") == "local":
            message = RESUME_WAITING
    if state.get("wake_request") is not None:
        return f"{message}\n{RESUME_WAKE}" if message else RESUME_WAKE
    return message


def launch_argv(
    claude: str, options: list[str], item: Launch, idle: bool = False
) -> list[str]:
    """Apply request options over the host defaults, without shell parsing.
    With `idle`, the command has no prompt."""
    argv = [claude, *options]
    for key in ("model", "effort", "name"):
        value = item.get(key)
        if value is not None:
            argv = without_option(argv, "--" + key)
            argv.append("--" + key + "=" + str(value))
    if not any(arg.split("=", 1)[0] == "--settings" for arg in options) and item.get(
        "launch"
    ):
        marker = {"HYPERSPACE_LAUNCH": item["launch"]}
        for link in ("parent", "origin"):
            if item.get(link):
                marker["HYPERSPACE_LAUNCH_" + link.upper()] = item.get(link, "")
        argv.extend(["--settings", json.dumps({"env": marker})])
    if idle:
        # Claude Code starts a job that waits for the first message (N-1 in
        # the attach new session spec).
        return [*argv, "--bg"]
    return [*argv, "--bg", "--", item.get("prompt", "")]


def launch_job_id(output: str) -> str | None:
    """Read only the job announcement of this start process. Claude Code
    2.1.301 adds ` · <name>` with `--name`, and a note in parentheses for an
    idle job (N-1 in the attach new session spec)."""
    match = re.search(
        r"^backgrounded · ([A-Za-z0-9_-]+)(?: · .*| \(.*\))?$",
        printable(output),
        re.MULTILINE,
    )
    return match[1] if match else None


def launch_session(config: Path, job: str, workspace: str) -> str | None:
    """Read a job identity only when its workspace agrees with the request."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", job):
        return None
    try:
        body = json.loads((config / "jobs" / job / "state.json").read_text())
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("cwd"), str)
            or os.path.realpath(body["cwd"]) != os.path.realpath(workspace)
        ):
            return None
        sid = body.get("sessionId")
        return validate_session_id(sid) if isinstance(sid, str) else None
    except (OSError, ValueError, ValidationError):
        return None


def save_launch_links(
    state: State,
    harness: str,
    sid: str,
    launch: str | None,
    parent: str | None,
    origin: str | None,
) -> None:
    """Keep launch links outside the transcript for every metadata upload. A
    direct launch has no launch id."""
    record = state.session(harness, sid)
    links = dict(record.metadata.get("links") or {})
    for key, value in (("launch", launch), ("parent", parent), ("origin", origin)):
        if value:
            links[key] = value
    record.metadata["links"] = links
    state.save_session(record, ("metadata",))
    state.put(f"launch_links:{harness}:{sid}", json.dumps(links))


@dataclass
class DirectLaunch:
    """The result of a direct launch: `session` when it started, else
    `reason`, and `job` if Claude Code made one."""

    session: str | None = None
    job: str | None = None
    reason: str | None = None


@dataclass
class Launcher:
    ctx: Context
    adapter: ClaudeCode
    claude: str
    interval: int
    # Stop after this many seconds with no live session; None: never.
    idle_exit: float | None
    run_rm: RunRm = run_rm
    # Called before each tick, for example to keep the token cache alive.
    before_tick: Callable[[], None] | None = None
    # Returns True if a launcher with --stay waits for the host lock. This
    # launcher then stops, so that the waiting launcher gets the lock.
    takeover: Callable[[], bool] | None = None
    # Restore and resume the sessions whose lease the host holds.
    resume_held: bool = False
    # Never exit; act on launches; stop idle sessions that wait for a message.
    stay: bool = False
    launches: bool | Literal["own"] = True
    # More Claude Code options for each resume, from the configuration.
    claude_args: list[str] = field(default_factory=list[str])
    # No resume while this many Claude Code processes run on the host, so
    # that many wakes at a time do not use all the memory of a runner.
    max_sessions: int = MAX_SESSIONS
    # Seconds of idle time before the process of a `ready` session, or of a
    # session that waits for a message, stops; 0: never.
    idle_stop: float = IDLE_STOP_OPEN
    # The workspace for a held session that has no workspace of its own.
    workspace: str = ""
    # The installed version of the client, read at each tick. None: unknown.
    installed: Callable[[], str | None] = installed_version
    # The version that this process runs. None: no restart for a new version.
    version: str | None = None
    run_claude: BgRunner = run_bg
    # Starts a CLI command in the background, for a trailing checkpoint.
    start: Detach = detach
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    # The time since the epoch, to compare with the times of Claude Code.
    wall: Callable[[], float] = time.time
    # Job name to (state.json mtime, time of the last check).
    _checked: dict[str, tuple[float, float]] = field(
        default_factory=dict[str, tuple[float, float]]
    )
    # Job name to (end of its idle turn, time of the last check, idle time
    # before a stop or None), for the live jobs that `stop_idle` checked.
    _idle_checked: dict[str, tuple[float, float, float | None]] = field(
        default_factory=dict[str, tuple[float, float, float | None]]
    )
    # Session id to the times of its recent resumes.
    _resumes: dict[str, deque[float]] = field(default_factory=dict[str, deque[float]])
    # Session id to (next deadline, wait, last reason) for a failed removal.
    _rm_backoff: dict[str, tuple[float, float, str]] = field(
        default_factory=dict[str, tuple[float, float, str]]
    )
    # The sessions at the resume limit, logged once until the limit ends.
    _limited: set[str] = field(default_factory=set[str])
    # The sessions that a resume copied, logged once by this launcher.
    _copy_logged: set[str] = field(default_factory=set[str])
    # The sessions with registry records from another pid domain, logged once
    # until the records go away.
    _foreign_logged: set[str] = field(default_factory=set[str])
    # The sessions with an unreadable job state, logged once until it goes
    # away.
    _unreadable_logged: set[str] = field(default_factory=set[str])
    # The sessions whose moved job blocks the resume (see `_moved_job`),
    # logged once until the block ends.
    _moved_logged: set[str] = field(default_factory=set[str])
    # True while the cap on processes holds resumes, so that it logs once.
    _capped: bool = False
    _launch_capped: bool = False
    _marker_off_logged: bool = False
    # The earliest time of the next restore of held sessions; None after a
    # restore with no failure.
    _restore_at: float | None = float("-inf")
    _restore_wait: float = 0.0
    # A new installed version that the last tick found.
    _upgrade: str | None = None

    def sweep(self, live: list[str]) -> None:
        """Close the stopped jobs of `done` sessions. A job whose session is
        not beyond doubt is never closed; the heartbeat says why. Also mark
        `done` the sessions that continued in a job that copied them (see
        `end_continued`): the job can be idle after the copy, so that no
        sync of it comes soon."""
        state, adapter = self.ctx.state, self.adapter
        now = self.clock()
        self.drop_empty_jobs()
        jobs = adapter.jobs(state.continued_from(adapter.harness))
        end_continued(self.ctx, adapter, jobs=jobs)
        by_name = {j.short: j for j in jobs}
        entries = load_unclosed(state, adapter)
        for entry in entries.values():
            if kill_unconfirmed(str(entry.get("reason", ""))):
                entry["recheck"] = True
        # A refusal of `claude rm` holds until the job goes away or its state
        # changes. The next check of the job replaces any other entry.
        kept = {
            short: e
            for short, e in entries.items()
            if short in by_name
            and (e.get("recheck") or by_name[short].mtime == e.get("mtime"))
        }
        if kept != entries:
            save_unclosed(state, adapter, kept)
        self._checked = {k: v for k, v in self._checked.items() if k in by_name}
        self._idle_checked = {
            k: v for k, v in self._idle_checked.items() if k in by_name
        }
        for job in jobs:
            if job.session_id is None:
                if job.own_id in live:
                    forget_recheck(state, adapter, job.short)
                else:
                    record_refusal(
                        state, adapter, job, blocked_reason(job), recheck=True
                    )
                continue
            if job.session_id in live:
                forget_recheck(state, adapter, job.short)
                self.stop_idle(job, job.session_id)
                continue
            # The timers of a process stop with it. The SessionEnd hook
            # removes their records, but it does not run after a kill. `live`
            # is from the start of the tick, so read the registry again.
            if state.timers(
                adapter.harness, job.session_id, float("-inf")
            ) and not adapter.is_running(job.session_id):
                state.drop_timers(adapter.harness, job.session_id)
            if job.short in kept and not kept[job.short].get("recheck"):
                continue
            seen = self._checked.get(job.short)
            if seen is not None and seen[0] == job.mtime and now - seen[1] < RECHECK:
                continue
            self._checked[job.short] = (job.mtime, now)
            result = try_close(self.ctx, adapter, job, self.claude, self.run_rm)
            if result is None:
                forget_recheck(state, adapter, job.short)
            else:
                record(state, adapter, job, result)
                current = adapter.job(job.short, state.continued_from(adapter.harness))
                if current is not None:
                    self._checked[job.short] = (current.mtime, now)

    @property
    def harness(self) -> str:
        return self.adapter.harness

    @property
    def config_dir(self) -> Path:
        return self.adapter.config_dir

    def final_heartbeat(self) -> None:
        send_heartbeat(self.ctx, self.adapter, [], self.interval, final=True)

    def acts_on_wakes(self) -> bool:
        """True if this launcher resumes a session for a wake request."""
        return self.ctx.api.has_capability(CAP_WAKE)

    def stop_idle(self, job: Job, sid: str) -> None:
        """Stop the process of the session's background job when the job is
        idle for the time that the session's status gives (`stop_after`). A
        job whose process runs a task or a Monitor is not idle. A job with
        an attached client, or whose process has a cron or a wakeup, does not
        stop. The job stays: an attach or a wake starts it again. A message
        to the session takes the wake path, and for a `done` session the
        server refuses it, so that the sender gets a bounce. The sweep closes
        the job of a `done` session after its process stops."""
        idle = self.adapter.idle_since(sid)
        if idle is None or idle[0] != job.short:
            return
        idle_for = self.wall() - idle[1]
        if idle_for < IDLE_STOP:
            return
        # One check of the server for each idle period, and again after
        # RECHECK, because the status can change on another host. Between
        # the checks, the last status gives the time of the stop.
        now = self.clock()
        seen = self._idle_checked.get(job.short)
        if (
            seen is not None
            and seen[0] == idle[1]
            and now - seen[1] < RECHECK
            and (seen[2] is None or idle_for < seen[2])
        ):
            return
        harness = self.adapter.harness
        if self.ctx.state.timers(harness, sid, self.wall()):
            return
        if self.adapter.attached({job.short, job.own_id, sid}):
            return
        with self.ctx.state.try_lock(harness, sid) as locked:
            if not locked:
                return
            try:
                after = self.stop_after(sid)
            except NotFound:
                after = None
            self._idle_checked[job.short] = (idle[1], now, after)
            if after is None or idle_for < after:
                return
            # A new turn can start while the server answers.
            if self.adapter.idle_since(sid) != idle:
                return
            code, output = self.run_rm([self.claude, "stop", job.short])
        if code == 0:
            log.info("%s: stopped the idle job %s", sid, job.short)
        else:
            log.warning(
                "%s: claude stop %s exited with status %d: %s",
                sid,
                job.short,
                code,
                clean_note(output) or "no output",
            )

    def stop_after(self, sid: str) -> float | None:
        """The idle time after which the process of the session stops, from
        its status on the server, or None if it does not stop. A session that
        waits for a message stops only with `--stay`: only a wake starts it
        again, and a launcher without `--stay` can exit first. A status write
        that waits in the queue is newer than the server's status, so the
        process stays while it is not `done`."""
        harness = self.adapter.harness
        if queued_reopen(self.ctx.state, harness, sid):
            return None
        event = self.ctx.api.state(harness, sid).get("status")
        if event is None:
            return None
        status = event["status"]
        if status == "done":
            return IDLE_STOP
        if self.idle_stop <= 0:
            return None
        if status == "ready":
            return self.idle_stop
        if (
            status == "waiting"
            and event.get("wake") == "message"
            and self.stay
            and self.acts_on_wakes()
        ):
            return self.idle_stop
        return None

    def resume_needed(self, live: list[str]) -> None:
        """Resume the sessions whose lease this host holds and that need a
        process, for status with `--resume-held` or for a pending wake."""
        filters: dict[str, str | list[str]] = (
            {"open": "1"} if self.resume_held else {"wake": "pending"}
        )
        held = self.ctx.api.all_sessions(
            None, harness=self.adapter.harness, lease_host=self.ctx.host, **filters
        )
        running = len(
            self.adapter.live_processes(
                self.ctx.state.continued_from(self.adapter.harness)
            )
        )
        waiting = 0
        for summary in held:
            sid = summary["session_id"]
            if sid in live:
                # The session runs again, for example after a resume by hand.
                self.ctx.state.delete(_copied_key(self.adapter.harness, sid))
            prompt = needs_process(
                summary, self.ctx.host, sid in live, self.resume_held
            )
            if prompt is None:
                continue
            if running >= self.max_sessions:
                waiting += 1
            elif self.resume(sid, prompt, summary["state"]["lease"].get("workspace")):
                running += 1
        if waiting and not self._capped:
            log.warning(
                "launcher: %d Claude Code processes run (at most %d); %d"
                " resumes wait until one stops",
                running,
                self.max_sessions,
                waiting,
            )
        self._capped = bool(waiting)

    def reject_foreign_launches(self) -> None:
        """Fail pending launches that another host made."""
        for item in self.ctx.api.pending_launches(self.adapter.harness):
            if item["caller"] == self.ctx.host:
                continue
            lid = item["launch"]
            try:
                self.ctx.api.claim_launch(self.adapter.harness, lid)
                self.ctx.api.fail_launch(self.adapter.harness, lid, FOREIGN_LAUNCH)
            except ApiError as exc:
                if exc.status != 409:
                    log.warning("launcher: launch %s: %s", lid, exc)
                continue
            except httpx.HTTPError as exc:
                log.warning("launcher: launch %s: %s", lid, exc)
                continue
            log.info("launcher: rejected foreign launch %s", lid)

    def launch_pending(self, launch_id: str | None = None) -> bool:
        """Claim pending launches once, or only the caller's local request.
        Return True if the process limit held a launch."""
        if not self.launches or not self.ctx.api.has_capability(CAP_LAUNCH):
            return False
        running = len(
            self.adapter.live_processes(
                self.ctx.state.continued_from(self.adapter.harness)
            )
        )
        candidates = (
            [launch_id]
            if launch_id is not None
            else [
                item["launch"]
                for item in self.ctx.api.pending_launches(self.adapter.harness)
            ]
        )
        if not candidates or running < self.max_sessions:
            self._launch_capped = False
        for lid in candidates:
            if running >= self.max_sessions:
                if not self._launch_capped:
                    log.warning("launcher: process limit holds pending launches")
                self._launch_capped = True
                break
            self._launch_capped = False
            try:
                item = self.ctx.api.claim_launch(self.adapter.harness, lid)
            except ApiError as exc:
                if exc.status == 409:
                    continue
                raise
            workspace = item.get("workspace") or self.workspace
            if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
                self.ctx.api.fail_launch(
                    self.adapter.harness,
                    lid,
                    "workspace must be an absolute existing directory",
                )
                continue
            if not item.get("prompt"):
                self.ctx.api.fail_launch(
                    self.adapter.harness, lid, "launch prompt is empty"
                )
                continue
            if (
                any(arg.split("=", 1)[0] == "--settings" for arg in self.claude_args)
                and not self._marker_off_logged
            ):
                log.warning(
                    "launcher: host settings disable the launch hook marker; use the launcher link"
                )
                self._marker_off_logged = True
            try:
                result = self.run_claude(
                    launch_argv(self.claude, self.claude_args, item),
                    workspace,
                    RESUME_TIMEOUT,
                    {},
                )
            except OSError as exc:
                self.ctx.api.fail_launch(
                    self.adapter.harness, lid, str(exc).splitlines()[0]
                )
                continue
            running += 1
            job = launch_job_id(result.output)
            sid = (
                launch_session(self.adapter.config_dir, job, workspace) if job else None
            )
            if sid:
                save_launch_links(
                    self.ctx.state,
                    self.adapter.harness,
                    sid,
                    lid,
                    item.get("parent"),
                    item.get("origin"),
                )
                try:
                    self.ctx.api.link_launch(self.adapter.harness, lid, sid)
                except ApiError as exc:
                    if exc.status != 409:
                        raise
                    log.error("launch %s: conflicting session link: %s", lid, exc)
            elif (
                result.returncode is not None and result.returncode != 0 and job is None
            ):
                self.ctx.api.fail_launch(
                    self.adapter.harness, lid, _reason(result.returncode, result.output)
                )
            else:
                log.error("launch %s: no session reported; do not retry", lid)
        return self._launch_capped

    def launch_direct(self, item: LaunchRequest, idle: bool = False) -> DirectLaunch:
        """Start a session on this host with no launch record. See "The
        start" in the direct launch spec. It has no environment marker, so
        only this method saves the links. With `idle`, the session gets no
        first message, and the prompt of `item` is not used."""
        if not self.launches:
            return DirectLaunch(reason="launches are off on this host")
        workspace = item.get("workspace") or self.workspace
        if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
            return DirectLaunch(
                reason="workspace must be an absolute existing directory"
            )
        if not idle and not item.get("prompt"):
            return DirectLaunch(reason="launch prompt is empty")
        running = len(
            self.adapter.live_processes(
                self.ctx.state.continued_from(self.adapter.harness)
            )
        )
        if running >= self.max_sessions:
            return DirectLaunch(
                reason=f"the host is at its limit of {self.max_sessions} "
                "Claude Code processes"
            )
        try:
            # A request has no launch id, so the argv has no marker.
            result = self.run_claude(
                launch_argv(self.claude, self.claude_args, cast(Launch, item), idle),
                workspace,
                RESUME_TIMEOUT,
                {},
            )
        except OSError as exc:
            return DirectLaunch(reason=str(exc).splitlines()[0])
        job = launch_job_id(result.output)
        sid = launch_session(self.adapter.config_dir, job, workspace) if job else None
        if sid:
            save_launch_links(
                self.ctx.state,
                self.adapter.harness,
                sid,
                None,
                item.get("parent"),
                item.get("origin"),
            )
            return DirectLaunch(session=sid, job=job)
        if result.returncode is not None and result.returncode != 0 and job is None:
            return DirectLaunch(reason=_reason(result.returncode, result.output))
        return DirectLaunch(
            job=job, reason="no session reported; the session can run, do not retry"
        )

    def start_idle(self, workspace: str) -> DirectLaunch:
        """Start a session in `workspace` with no first message, for
        `attach --new`. Record its job, so that `drop_empty` can remove the
        job if the session gets no message."""
        item: LaunchRequest = {
            "host": self.ctx.host,
            "prompt": "",
            "workspace": workspace,
        }
        result = self.launch_direct(item, idle=True)
        if result.session is not None and result.job is not None:
            self.ctx.state.put(
                self._new_job_prefix() + result.job,
                json.dumps({"session": result.session, "at": self.wall()}),
            )
        return result

    def _new_job_prefix(self) -> str:
        return f"{NEW_JOB_KEY}:{source_id(self.adapter.config_dir)}:"

    def drop_empty(self, short: str, sid: str) -> bool:
        """Remove the job `short` of the new session `sid` if the session got
        no message (see "Cleanup" in the attach new session spec). Such a
        session has no transcript, so the server does not know it, and the
        idle stop never stops it (N-2). Return True if the job was removed."""
        adapter, state = self.adapter, self.ctx.state
        key = self._new_job_prefix() + short
        job = adapter.job(short)
        if (
            job is None
            or job.own_id != sid
            or job.resumes not in (None, sid)
            or job.worktree is not None
            or adapter.find_transcripts(sid)
        ):
            # The job is gone, or it is now a normal session. After a `/clear`
            # or a `/resume` in the job, it continues a different session.
            state.delete(key)
            return False
        if adapter.attached({short, sid}):
            return False
        if adapter.own_process_runs(sid) and adapter.idle_since(sid) is None:
            return False
        code, output = self.run_rm([self.claude, "rm", short])
        if code != 0:
            first = next(iter(printable(output).splitlines()), "")
            log.warning(
                "%s: claude rm %s exited with status %d: %s", sid, short, code, first
            )
            return False
        state.delete(key)
        projects.drop_project(state, adapter.harness, sid)
        log.info("%s: removed the job %s: the new session got no message", sid, short)
        return True

    def drop_empty_jobs(self) -> None:
        """Remove the jobs of new sessions with no message that are older
        than `EMPTY_JOB_AGE`. `attach --new` can end before its cleanup, for
        example when an SSH connection breaks."""
        prefix = self._new_job_prefix()
        for key, value in self.ctx.state.items(prefix):
            try:
                record = json.loads(value)
                sid, at = str(record["session"]), float(record["at"])
            except (ValueError, TypeError, KeyError):
                self.ctx.state.delete(key)
                continue
            if self.wall() - at >= EMPTY_JOB_AGE:
                self.drop_empty(key[len(prefix) :], sid)

    def resume(self, sid: str, prompt: str | None, home: str | None = None) -> bool:
        """Resume a session as a background job, with `prompt` as its first
        message. With no prompt, the job waits for the user and runs no turn
        (A-1 in the attach spec). Start `claude` in `home` (the lease
        workspace) if it is here, else in the recorded workspace.
        Claude Code 2.1.301 refuses to start in a directory that the user did
        not trust, and `--resume` then moves the session to its last
        directory, which can be an untrusted worktree. Do not resume while
        another process holds its sync lock. First remove the job records
        under its id (see `_resume_options`). Return True if `claude --bg`
        succeeded and the job did not fail at its start."""
        now = self.clock()
        backoff = self._rm_backoff.get(sid)
        if backoff is not None and now - (backoff[0] - backoff[1]) > RM_BACKOFF_MAX:
            self._rm_backoff.pop(sid, None)
            backoff = None
        if backoff is not None and now < backoff[0]:
            return False
        recent = self._resumes.setdefault(sid, deque[float]())
        while recent and now - recent[0] >= RESUME_WINDOW:
            recent.popleft()
        if len(recent) >= MAX_RESUMES:
            # An error, because the session then stays stopped while the
            # runner looks healthy.
            if sid not in self._limited:
                self._limited.add(sid)
                log.error(
                    "%s: resumed %d times in an hour; no resume for %.0f min",
                    sid,
                    len(recent),
                    (recent[0] + RESUME_WINDOW - now) / 60,
                )
            return False
        self._limited.discard(sid)
        harness = self.adapter.harness
        copy = self.ctx.state.get(_copied_key(harness, sid))
        if copy is not None:
            # Each resume would start one more copy, because only a run of
            # the session under its own id ends its wake request.
            if sid not in self._copy_logged:
                self._copy_logged.add(sid)
                log.error(
                    "%s: not resumed: an earlier resume copied it as %s; stop the"
                    " copies, then resume it by hand",
                    sid,
                    copy,
                )
            return False
        # Hold the session's sync lock from the checks until `claude --bg`
        # returns, so that no restore or sync starts between them. The new
        # process does not inherit the lock, and its hooks wait for the lock
        # only for a limited time.
        with self._hold(sid) as locked:
            if not locked:
                log.info("%s: not resumed: a sync or a restore of it runs", sid)
                return False
            if self.ctx.state.get(f"restore_pending:{harness}:{sid}"):
                # The restore retry must complete the restore first.
                log.info("%s: not resumed: its restore is not complete", sid)
                return False
            recorded = self.ctx.state.session(harness, sid).workspace
            workspace = next(
                (
                    w
                    for w in (home, recorded)
                    if w and os.path.isabs(w) and os.path.isdir(w)
                ),
                None,
            )
            # Only a session with a local transcript under this id, so that
            # the id is a valid file name and `claude --resume` finds it.
            if workspace is None or not self.adapter.find_transcripts(sid):
                log.warning("%s: not resumed: no local copy or no workspace", sid)
                return False
            moved = self._moved_job(sid)
            if moved is not None:
                if sid not in self._moved_logged:
                    self._moved_logged.add(sid)
                    log.error("%s: not resumed: %s", sid, moved)
                return False
            self._moved_logged.discard(sid)
            # Claude Code starts a copy under a new id if the session runs.
            if self.adapter.is_running(sid):
                return False
            stale = self.adapter.foreign_registrations(sid)
            if stale:
                if sid not in self._foreign_logged:
                    self._foreign_logged.add(sid)
                    log.error(
                        "%s: not resumed: Claude Code counts it as running in"
                        " another pid domain (%s); if no process there runs it,"
                        " remove these files",
                        sid,
                        ", ".join(str(p) for p in stale),
                    )
                return False
            self._foreign_logged.discard(sid)
            unreadable = self.adapter.unreadable_job(sid)
            if unreadable is not None:
                if sid not in self._unreadable_logged:
                    self._unreadable_logged.add(sid)
                    log.error(
                        "%s: not resumed: the job state %s has no valid session"
                        " id, so a resume would start a copy; if no process"
                        " runs the job, remove its directory",
                        sid,
                        unreadable,
                    )
                return False
            self._unreadable_logged.discard(sid)
            prepared = self._resume_options(sid)
            if prepared is None:
                return False
            options, kept = prepared
            argv = [self.claude, *options, "--bg", "--resume", sid]
            if prompt is not None:
                argv.append(prompt)
            before = self.adapter.job_names()
            recent.append(self.clock())
            result = self.run_claude(argv, workspace, RESUME_TIMEOUT, {})
        if result.returncode != 0:
            first = next(iter(printable(result.output).splitlines()), "")
            log.warning("%s: resume failed (%s): %s", sid, result.returncode, first)
            return False
        failure = self._start_failure(sid, before, kept)
        copy = self._copy_id(sid, before, result.output)
        if copy is not None:
            log.error(
                "%s: the resume copied the session under the new id %s", sid, copy
            )
            # Claude Code gives its reason in the same note.
            for line in printable(result.output).splitlines():
                if "copy" in line:
                    log.error("%s: claude --bg: %s", sid, line.strip())
            self.ctx.state.put(_copied_key(harness, sid), copy)
        if failure is not None:
            log.warning("%s: resume failed: %s", sid, failure)
            return False
        log.info("%s: resumed in %s", sid, workspace)
        return True

    def _moved_job(self, sid: str) -> str | None:
        """Why a job with the session's id that continues another session
        blocks the resume, or None. A `/clear` or a `/resume` in a job moves
        it to another session, but the job keeps its id. Claude Code 2.1.301
        `claude --bg --resume <sid>` with no options then wakes the job into
        the other session (measured on 2026-12-02). `_resume_options`
        removes such a job. It must not remove a job that runs or that has a
        worktree."""
        runs: dict[str, LocalRun] | None = None
        for job in self.adapter.jobs():
            other = job.resumes
            if job.own_id != sid or other is None or other == sid:
                continue
            if runs is None:
                runs = self.adapter.local_runs()
            run = runs.get(other)
            if run is not None and run.kind == "running" and run.short == job.short:
                return (
                    f"its job {job.short} now continues the session {other},"
                    " which runs; stop that job first"
                )
            if job.worktree is not None:
                return (
                    f"its job {job.short} now continues the session {other}"
                    " and has a worktree, so a resume would open that session;"
                    f" to resume this session, remove the job (claude rm"
                    f" {job.short})"
                )
        return None

    def _resume_options(self, sid: str) -> tuple[list[str], Job | None] | None:
        """The launcher's Claude Code options for the resume, and the job
        that the resume continues in place, if any. None if the session must
        not resume. With a job record under the session's own
        id, Claude Code 2.1.301 `claude --bg --resume` with options copies
        the session under a new id. Thus remove such records with
        `claude rm` first. A job with a worktree stays, because `claude rm`
        can remove the worktree, which can be the session's workspace. Its
        resume has no options, and then continues the session with the
        job's saved options. Thus the launcher first puts its own options,
        and the session's own model and effort level, into them."""
        jobs = [j for j in self.adapter.jobs() if j.own_id == sid]
        if not jobs:
            self._rm_backoff.pop(sid, None)
            return self._session_options(sid, model=False), None
        kept = next((j for j in jobs if j.worktree is not None), None)
        if kept is not None:
            log.info(
                "%s: the job %s has a worktree, so it keeps its saved options",
                sid,
                kept.short,
            )
            return [], self._keep_session_options(sid, kept)
        for job in jobs:
            # Never with --discard-unpushed or --force-remove-worktree: a
            # refusal keeps the work, and the user decides.
            code, output = remove_job(self.adapter, job, self.claude, self.run_rm)
            if code != 0:
                reason = _reason(code, output)
                previous = self._rm_backoff.get(sid)
                wait = min(
                    previous[1] * 2 if previous else self.interval, RM_BACKOFF_MAX
                )
                if previous is None or previous[2] != reason:
                    log.warning(
                        "%s: not resumed: claude rm %s: %s", sid, job.short, reason
                    )
                self._rm_backoff[sid] = (self.clock() + wait, wait, reason)
                return None
            self._rm_backoff.pop(sid, None)
            if job.resumes is not None and job.resumes != sid:
                log.info(
                    "%s: removed the job %s, which continued the session %s,"
                    " before the resume",
                    sid,
                    job.short,
                    job.resumes,
                )
            else:
                log.info("%s: removed the job %s before the resume", sid, job.short)
        if not self.adapter.find_transcripts(sid):
            log.error("%s: not resumed: no transcript after claude rm", sid)
            return None
        return self._session_options(sid, model=False), None

    def _session_options(self, sid: str, model: bool) -> list[str]:
        """The launcher's Claude Code options, with the effort level of the
        session's last turn in place of an effort level in them, and with
        `model` its model too. Claude Code 2.1.301 `claude --resume` takes the
        model from the transcript, but never the effort level."""
        options = self.claude_args
        newest = self._newest_transcript(sid)
        if newest is not None:
            turn = (("--effort", self.adapter.effort(newest)),)
            if model:
                turn = (("--model", self.adapter.model(newest)), *turn)
            for option, value in turn:
                if value is not None:
                    options = [*without_option(options, option), option, value]
        return options

    def _keep_session_options(self, sid: str, kept: Job) -> Job:
        """Put the launcher's options, with the model and the effort level of
        the session's last turn, into the saved options of the job `kept`,
        and return the job as it is then. The saved options come from the
        start of the job, so they can have an old channel or model, and the
        resume uses them in place of the model in the transcript."""
        # Claude Code saves a `--model` in the options of each job.
        options = self._session_options(sid, model=True)
        try:
            changed = self.adapter.set_saved_options(kept.short, options)
        except OSError as exc:
            log.warning("%s: the saved options of job %s: %s", sid, kept.short, exc)
            return kept
        if not changed:
            return kept
        log.info(
            "%s: the job %s resumes with its saved options, changed to %s",
            sid,
            kept.short,
            shlex.join(options),
        )
        # Read the job again: `_start_failure` takes a change of the time of
        # its state as the new start, and the rewrite changed that time.
        return self.adapter.job(kept.short) or kept

    def _newest_transcript(self, sid: str) -> Path | None:
        """The session's local transcript that changed last, or None."""
        newest: tuple[float, Path] | None = None
        for path in self.adapter.find_transcripts(sid):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest[0]:
                newest = (mtime, path)
        return newest[1] if newest else None

    def _copy_id(self, sid: str, before: set[str], output: str) -> str | None:
        """The id of a copy that `claude --bg --resume` started in place of
        the session, or None. Claude Code says so in its output, and the
        state of the new job has the copy's id."""
        note = _COPY_NOTE.search(printable(output))
        if note is not None:
            return note.group(1)
        short = self.adapter.new_job(before, sid)
        job = self.adapter.job(short) if short else None
        if job is not None and job.own_id != sid:
            return job.own_id
        return None

    def _start_failure(
        self, sid: str, before: set[str], kept: Job | None = None
    ) -> str | None:
        """Why the job that `claude --bg` made for the session, or the job
        `kept` that it continues, failed before its process started, or None.
        None also if the launcher cannot find the job or read its state, or
        if the job still starts after START_CHECK seconds."""
        deadline = self.clock() + START_CHECK
        short: str | None = None
        while True:
            short = short or self.adapter.new_job(before, sid)
            if short is None and kept is not None:
                again = self.adapter.job(kept.short)
                # Only a state.json that changed after `claude --bg` shows
                # this start, not the state from before it.
                if again is not None and again.mtime != kept.mtime:
                    short = kept.short
            start = self.adapter.job_start(short) if short else None
            if start is not None and not start.starting:
                if not start.failed:
                    return None
                detail = clean_note(printable(start.detail)) or "no detail"
                return f"the job {short} failed at its start: {detail}"
            if self.clock() >= deadline:
                return None
            self.sleep(_START_POLL)

    @contextmanager
    def _hold(self, sid: str) -> Iterator[bool]:
        """Hold the session's sync lock as `try_lock` does. After the release,
        start a checkpoint if the session is dirty. A checkpoint that started
        during the hold did not get the lock, so it did not sync. No other
        process syncs for its mark (see "Checkpoint scheduling" in the
        spec)."""
        locked = False
        try:
            with self.ctx.state.try_lock(self.adapter.harness, sid) as locked:
                yield locked
        finally:
            if locked:
                self._checkpoint_if_dirty(sid)

    def _checkpoint_if_dirty(self, sid: str) -> None:
        harness = self.adapter.harness
        if self.ctx.state.dirty_since(harness, sid) is None:
            return
        # A dirty session has a transcript path, because the checkpoint sync
        # records the path before it marks the session.
        transcript = self.ctx.state.session(harness, sid).transcript
        if not transcript:
            return
        try:
            self.start(["--quiet", "sync", "--checkpoint", "--transcript", transcript])
        except OSError as exc:
            log.warning("%s: no checkpoint after the resume: %s", sid, exc)

    def tick(self) -> list[str]:
        """Send a heartbeat and sweep stopped jobs. With `--resume-held`,
        restore the held sessions. Resume the sessions that need a process.
        With `--stay`, act on launches. Return the live sessions."""
        live = self.adapter.live_sessions(
            self.ctx.state.continued_from(self.adapter.harness)
        )
        try:
            if self.before_tick is not None:
                self.before_tick()
            # Send the heartbeat before the resumes, so that a stale `live`
            # from before a restart clears.
            wakes = self.acts_on_wakes()
            acts = self.stay and self.ctx.api.has_capability(CAP_LAUNCH)
            launches = acts and self.launches is True
            send_heartbeat(
                self.ctx,
                self.adapter,
                live,
                self.interval,
                wakes=wakes,
                launches=launches,
            )
            self.sweep(live)
            if self.resume_held:
                self.restore()
            if self.resume_held or wakes:
                self.resume_needed(live)
            if launches:
                self.launch_pending()
            elif acts and self.launches == "own":
                self.reject_foreign_launches()
        except (ApiError, httpx.HTTPError, OSError) as exc:
            # The next tick tries again.
            log.warning("launcher: %s: %s", type(exc).__name__, exc)
        return live

    def restore(self) -> None:
        """With `--resume-held`: restore the held sessions at the first
        tick. After a failure, try again at later ticks with a doubling wait,
        until a restore has no failure."""
        if self._restore_at is None or self.clock() < self._restore_at:
            return
        try:
            result = restore_held(self.ctx, self.adapter, self.workspace)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            log.warning("launcher: restore of held sessions: %s", exc)
        else:
            log.info("launcher: restored %d held sessions", result.restored)
            if not result.failed:
                self._restore_at = None
                return
        wait = max(self._restore_wait * 2, self.interval)
        self._restore_wait = min(wait, RESTORE_RETRY_MAX)
        self._restore_at = self.clock() + self._restore_wait
        log.info("launcher: restore again in %d s", self._restore_wait)

    def run(self, max_ticks: int | None = None) -> int:
        last_live = self.clock()
        ticks = 0
        while max_ticks is None or ticks < max_ticks:
            ticks += 1
            if self.takeover is not None and self.takeover():
                # Send no last heartbeat. The sessions still run, and the new
                # launcher sends the next heartbeat for the same source.
                log.info("launcher: a launcher with --stay takes over; stopping")
                return 0
            if self.tick():
                last_live = self.clock()
            elif (
                self.idle_exit is not None
                and self.clock() - last_live >= self.idle_exit
            ):
                try:
                    send_heartbeat(
                        self.ctx, self.adapter, [], self.interval, final=True
                    )
                except (ApiError, httpx.HTTPError) as exc:
                    log.warning("launcher: last heartbeat: %s", exc)
                log.info("launcher: no live session; stopping")
                return 0
            if self.upgraded():
                return RESTART
            self.sleep(self.interval)
        return 0

    def upgraded(self) -> bool:
        """True if the installed version is not the version that this
        process runs, and the tick before found the same installed version.
        Thus an install that is not complete does not cause a restart."""
        found = self.installed()
        if self.version is None or found is None or found == self.version:
            self._upgrade = None
            return False
        if found != self._upgrade:
            self._upgrade = found
            log.info("launcher: client %s is installed", found)
            return False
        log.info("launcher: restart from client %s to %s", self.version, found)
        return True
