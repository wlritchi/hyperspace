"""The launcher code that does not depend on a harness: the host lock, the
restart after an upgrade, the registration of the host, the selection of
the held sessions that need a process, and the environment of a harness
process that the client starts. The drivers of each harness use it. See
"Launcher" in the session status spec, and "Harness drivers in the
launcher" in the agy sessions spec.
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
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from hyperspace_client.api import ApiError
from hyperspace_client.reach import Way
from hyperspace_client.state import State
from hyperspace_client.sync import Context, register_host
from hyperspace_protocol import (
    CAP_LIVENESS,
    MAX_HEARTBEAT_SESSIONS,
    HeartbeatRequest,
    SessionSummary,
    UnclosedSession,
)

log = logging.getLogger("hyperspace")

OFF_ENV = "HYPERSPACE_LAUNCHER"

# A new job with no message is removed after this time, if `attach --new`
# did not remove it (see "Cleanup" in the attach new session spec).
EMPTY_JOB_AGE = 600.0

# A stopped job whose session is not `done` is checked again after this time,
# or at once when its state.json changes.
RECHECK = 900.0

# The process of a `done` session stops when its turn ended this long ago.
IDLE_STOP = 120.0

# The start of each message that the client gives a session as a prompt. A
# prompt with this start is not from the user (see "Hook events" in the
# harness plugins spec).
WAKE_PREFIX = "[hyperspace] "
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
RESUME_WAKE = (
    "[hyperspace] Messages arrived, or a scheduled wake came due, while this "
    "session was stopped."
)

# At most this many resumes of one session in RESUME_WINDOW seconds, so that a
# session that stops at once is not resumed in a loop.
MAX_RESUMES = 5
RESUME_WINDOW = 3600.0

# The default of `max_sessions`.
MAX_SESSIONS = 10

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


def source_id(config_dir: Path) -> str:
    """The id of a harness config directory: the launcher's lock name, the
    heartbeat's source, and the key of the launcher's state."""
    return hashlib.sha256(str(config_dir.resolve()).encode()).hexdigest()[:16]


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


# The distributions of an environment: the version of each, by its
# normalized name.
Installation = dict[str, str]


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def installation() -> Installation | None:
    """The distributions that are installed now on the import path of this
    process. None if the client is not one of them. A change of a harness
    plugin or of a dependency, with no new client version, also changes the
    result."""
    importlib.invalidate_caches()
    found: Installation = {}
    try:
        for dist in importlib.metadata.distributions():
            meta = dist.metadata
            # During an install, the metadata can be incomplete.
            if "Name" not in meta or "Version" not in meta:
                continue
            # Python imports the first distribution of a name on the path.
            found.setdefault(_normal(meta["Name"]), meta["Version"])
    except OSError:
        return None
    return found if _normal(DISTRIBUTION) in found else None


def changes(old: Installation, new: Installation) -> str:
    """The differences between two installations, for the log."""
    out: list[str] = []
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        if before is None:
            out.append(f"{name} {after} (new)")
        elif after is None:
            out.append(f"{name} {before} (removed)")
        else:
            out.append(f"{name} {before} -> {after}")
    return ", ".join(out)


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


def queued_reopen(state: State, harness: str, session_id: str) -> bool:
    """True if a status write that is not `done` waits in the queue."""
    queued = state.wanted_status(harness, session_id)
    return queued is not None and queued[0].get("status") != "done"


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


def send_heartbeat(
    ctx: Context,
    harness: str,
    config_dir: Path,
    live: Sequence[str],
    interval: int,
    unclosed: Sequence[UnclosedSession] = (),
    final: bool = False,
    wakes: bool = False,
    launches: bool = False,
) -> None:
    """Send the heartbeat of the harness config directory `config_dir`. It
    includes the sessions that the driver did not close (`unclosed`),
    because each heartbeat replaces the earlier list of its source."""
    request: HeartbeatRequest = {
        "interval": interval,
        "source": source_id(config_dir),
        "sessions": [
            {"harness": harness, "session_id": sid}
            for sid in live[:MAX_HEARTBEAT_SESSIONS]
        ],
        "harnesses": [harness],
    }
    if unclosed:
        request["unclosed"] = list(unclosed[:MAX_HEARTBEAT_SESSIONS])
    if wakes:
        request["wakes"] = True
    if launches:
        request["launches"] = True
    if final:
        request["final"] = True
    ctx.api.heartbeat(request)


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
    `reason`, and `job` if the harness made a background job."""

    session: str | None = None
    job: str | None = None
    reason: str | None = None


# Set for a backfill turn: `hyperspace status`, `done` and `reopen` then act
# only on the session of the turn, and not as the user. The allow rules
# permit the commands with any arguments.
SELF_ONLY_ENV = "HYPERSPACE_STATUS_SELF_ONLY"


@dataclass(frozen=True)
class RunResult:
    # None after a timeout.
    returncode: int | None
    output: str


def without_option(args: list[str], option: str) -> list[str]:
    """`args` without `<option> <value>` and `<option>=<value>`."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg == option:
            skip = True
        elif not arg.startswith(f"{option}="):
            out.append(arg)
    return out
