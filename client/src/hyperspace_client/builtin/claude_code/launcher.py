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

import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from hyperspace_client import attach, projects
from hyperspace_client.api import NotFound
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode, Job, LocalRun
from hyperspace_client.builtin.claude_code.status import end_continued
from hyperspace_client.drivers import Ticker, alone
from hyperspace_client.harness_api import (
    AttachCommand,
    Live,
    NewStart,
    Restorer,
    Settled,
    Started,
    TickKit,
    child_env,
)
from hyperspace_client.launch_common import (
    EMPTY_JOB_AGE,
    MAX_RESUMES,
    MAX_SESSIONS,
    RECHECK,
    RESUME_WINDOW,
    Detach,
    DirectLaunch,
    Installation,
    RunResult,
    detach,
    installation,
    queued_reopen,
    source_id,
    without_option,
)
from hyperspace_client.launch_common import send_heartbeat as common_heartbeat
from hyperspace_client.state import State
from hyperspace_client.status import clean_note, printable
from hyperspace_client.sync import Context
from hyperspace_client.teleport import TeleportError, back_up
from hyperspace_protocol import (
    Launch,
    LaunchRequest,
    UnclosedSession,
    ValidationError,
    validate_session_id,
)

log = logging.getLogger("hyperspace")

# The state key of the jobs that `claude rm` refused, by job name. Each
# harness config directory has its own key, with its source id at the end.
UNCLOSED_KEY = "launcher_unclosed"
# The state keys of the jobs that `attach --new` started, until the session
# gets a message or the job goes: `new_job:<source id>:<job name>`.
NEW_JOB_KEY = "new_job"
RM_TIMEOUT = 120.0
# `--close-job` waits at most this long for the session's process to stop.
CLOSE_WAIT = 300.0
# The default idle time before the process of a `ready` session, or of a
# session that waits for a message, stops. It is more than the one hour of
# the prompt cache of Claude Code, so that Claude Code has the time to do its
# own compaction before the cache expires.
IDLE_STOP_OPEN = 65 * 60.0
_POLL = 1.0
# `claude --bg` returns when the daemon has the job.
RESUME_TIMEOUT = 120.0
# After `claude --bg` returns, the launcher waits at most this long for the
# job's process to start or to fail. `claude --bg` returns before the process
# starts, so its exit status does not show a failed start.
START_CHECK = 10.0
_START_POLL = 0.5
# The longest wait after a failed job removal, in seconds.
RM_BACKOFF_MAX = 15 * 60
# Claude Code 2.1.301 writes this note when `claude --bg --resume` starts a
# copy under a new id, for example "... so this started a copy as f2b49853."
_COPY_NOTE = re.compile(r"started a copy as ([A-Za-z0-9_-]+)")


# The most output of `claude --bg` that the launcher reads.
_MAX_OUTPUT = 64 * 1024


# The output of `claude --bg` in a directory that the user did not trust (N-3
# in the attach new session spec).
UNTRUSTED = "Workspace not trusted"
# The local states of a background job in the list of `attach`.
RUNNING = "job running"
STOPPED = "job stopped"
# The longest wait for the job of a resume to show in the registry.
JOB_WAIT = 10.0
RunRm = Callable[[list[str]], tuple[int, str]]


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


def unclosed_sessions(state: State, adapter: ClaudeCode) -> list[UnclosedSession]:
    """The sessions of the jobs that the launcher did not close, with the
    reason."""
    return [
        {"harness": adapter.harness, "session_id": sid, "reason": e["reason"]}
        for e in load_unclosed(state, adapter).values()
        for sid in [e["session_id"], *e.get("also", [])]
    ]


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
    refused jobs that the launcher recorded."""
    common_heartbeat(
        ctx,
        adapter.harness,
        adapter.config_dir,
        live,
        interval,
        unclosed=unclosed_sessions(ctx.state, adapter),
        final=final,
        wakes=wakes,
        launches=launches,
    )


def _reason(code: int, output: str) -> str:
    for line in printable(output).splitlines():
        note = clean_note(line)
        if note:
            return note
    return f"claude exited with status {code}"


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


def _copied_key(harness: str, sid: str) -> str:
    """The local state key of a session that a resume copied."""
    return f"resume_copied:{harness}:{sid}"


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
    # The installation, read at each tick. None: unknown.
    installed: Callable[[], Installation | None] = installation
    # The installation at the start of this process. None: no restart for
    # a change of the installation.
    at_start: Installation | None = None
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
    # Not used: Claude Code has no plugin that the launcher checks.
    plugin_active: bool = False
    # The jobs of the sessions, from the last `maintain`.
    # The jobs of the last sweep that have a session, by short id. More
    # than one job can have the same session.
    _jobs: dict[str, Job] = field(default_factory=dict[str, Job])
    _core: Ticker | None = None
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
    _marker_off_logged: bool = False

    @property
    def core(self) -> Ticker:
        """The core tick of this driver."""
        if self._core is None:
            self._core = Ticker(self)
        return self._core

    @property
    def harness(self) -> str:
        return self.adapter.harness

    @property
    def config_dir(self) -> Path:
        return self.adapter.config_dir

    @property
    def restorer(self) -> Restorer:
        return self.adapter

    def context(self) -> Context:
        return self.ctx

    # --- The primitives of the core tick ---------------------------------------

    def live(self) -> dict[str, Live]:
        """The sessions that a live Claude Code process on this host can
        write (see `ClaudeCode.live_processes`)."""
        continued = self.ctx.state.continued_from(self.adapter.harness)
        runs = self.adapter.local_runs(continued)
        out: dict[str, Live] = {}
        for sid in self.adapter.live_sessions(continued):
            run = runs.get(sid)
            out[sid] = (
                as_live(run) if run is not None and run.kind != "stopped" else Live()
            )
        return out

    def processes(self) -> int:
        continued = self.ctx.state.continued_from(self.adapter.harness)
        return len(self.adapter.live_processes(continued))

    def unclosed(self) -> list[UnclosedSession]:
        return unclosed_sessions(self.ctx.state, self.adapter)

    def maintain(self, live: Mapping[str, Live], kit: TickKit, /) -> None:
        """Remove the jobs of new sessions with no message, and close the
        stopped jobs of `done` sessions (see `sweep`). Forget the copy of a
        session that runs again, for example after a resume by hand."""
        self._sweep(list(live))
        self._forget_copies(live)

    def _forget_copies(self, live: Collection[str]) -> None:
        prefix = _copied_key(self.adapter.harness, "")
        for key, _ in self.ctx.state.items(prefix):
            if key[len(prefix) :] in live:
                self.ctx.state.delete(key)

    def sweep(self, live: list[str]) -> None:
        """`maintain`, then the idle stop of the core."""
        self._sweep(live)
        sessions = {j.session_id for j in self._jobs.values()}
        self.core.stop_idle({sid: Live() for sid in live if sid in sessions})

    def _sweep(self, live: list[str]) -> None:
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
        self._jobs = {j.short: j for j in jobs if j.session_id is not None}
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

    def idle_since(self, session_id: str, live: Live) -> float | None:
        """When the process of the session's background job became idle. A
        job whose process runs a task or a Monitor is not idle. A job with
        an attached client, or whose process has a cron or a wakeup, does not
        stop. The job stays: an attach or a wake starts it again. The sweep
        closes the job of a `done` session after its process stops."""
        idle = self.adapter.idle_since(session_id)
        job = self._jobs.get(idle[0]) if idle is not None else None
        if idle is None or job is None or job.session_id != session_id:
            return None
        if self.ctx.state.timers(self.adapter.harness, session_id, self.wall()):
            return None
        if self.adapter.attached({job.short, job.own_id, session_id}):
            return None
        return idle[1]

    def stop(self, session_id: str, live: Live) -> None:
        idle = self.adapter.idle_since(session_id)
        job = self._jobs.get(idle[0]) if idle is not None else None
        if job is None or job.session_id != session_id:
            return
        code, output = self.run_rm([self.claude, "stop", job.short])
        if code == 0:
            log.info("%s: stopped the idle job %s", session_id, job.short)
        else:
            log.warning(
                "%s: claude stop %s exited with status %d: %s",
                session_id,
                job.short,
                code,
                clean_note(output) or "no output",
            )

    def launch(
        self, item: Launch | LaunchRequest, workspace: str, launch_id: str | None
    ) -> Started:
        if (
            launch_id is not None
            and any(arg.split("=", 1)[0] == "--settings" for arg in self.claude_args)
            and not self._marker_off_logged
        ):
            log.warning(
                "launcher: host settings disable the launch hook marker; use the launcher link"
            )
            self._marker_off_logged = True
        return self._start(item, workspace, idle=False)

    def _start(
        self, item: Launch | LaunchRequest, workspace: str, idle: bool
    ) -> Started:
        """Run `claude --bg` for a new session. A request with no launch id
        gives an argv with no marker."""
        try:
            result = self.run_claude(
                launch_argv(self.claude, self.claude_args, cast(Launch, item), idle),
                workspace,
                RESUME_TIMEOUT,
                {},
            )
        except OSError as exc:
            return Started(reason=str(exc).splitlines()[0], ran=False)
        job = launch_job_id(result.output)
        sid = launch_session(self.adapter.config_dir, job, workspace) if job else None
        if sid:
            return Started(session=sid, handle=job)
        if result.returncode is not None and result.returncode != 0 and job is None:
            return Started(reason=_reason(result.returncode, result.output))
        return Started(handle=job)

    def started(self, session_id: str) -> None:
        return

    # --- The primitives of attach ----------------------------------------------

    def local(self, state: State) -> dict[str, Live]:
        continued = state.continued_from(self.adapter.harness)
        return {
            sid: as_live(run) for sid, run in self.adapter.local_runs(continued).items()
        }

    def local_copies(self) -> set[str]:
        return set(self.adapter.transcript_index())

    def resume_attach(self, session_id: str, home: str | None) -> Live | str | None:
        """Resume the session, then wait for its job: a running job, or after
        `JOB_WAIT`, any job."""
        if not self.resume(session_id, None, home):
            return None
        deadline = self.clock() + JOB_WAIT
        while True:
            found = self.local(self.ctx.state).get(session_id)
            if found is not None and found.kind == "running":
                break
            if self.clock() >= deadline:
                found = found if found is not None and found.stopped else None
                break
            self.sleep(0.5)
        if found is None or found.handle is None:
            return "resumed, but its job is not in the job list"
        return found

    def attach_argv(self, session_id: str | None, live: Live) -> AttachCommand:
        short = live.handle or ""
        return AttachCommand(
            [self.claude, "attach", short],
            f"claude attach {short}",
            in_workspace=session_id is not None,
        )

    def start_new(self, workspace: str) -> NewStart:
        result = self.start_idle(workspace)
        if result.session is None or result.job is None:
            return NewStart(reason=result.reason, handle=result.job)
        live = Live(managed=True, handle=result.job)
        return NewStart(live, result.session, handle=result.job)

    def settle(
        self, live: Live | None, session_id: str | None = None, new: bool = False
    ) -> Settled:
        """Remove the job of a new session that got no message (see
        `drop_empty`). With None, remove the old such jobs."""
        if live is None:
            self.drop_empty_jobs()
            return Settled()
        if not new or live.handle is None or session_id is None:
            return Settled(session=session_id)
        if self.drop_empty(live.handle, session_id):
            return Settled(stopped=True)
        return Settled(session=session_id)

    # --- Entry points for the tests: thin wrappers into the core tick -------------

    def final_heartbeat(self) -> None:
        self.core.final_heartbeat()

    def resume_needed(self, live: list[str]) -> None:
        self._forget_copies(live)
        self.core.resume_needed({sid: Live() for sid in live})

    def reject_foreign_launches(self) -> None:
        self.core.reject_foreign_launches()

    def launch_pending(self, launch_id: str | None = None) -> bool:
        return self.core.launch_pending(launch_id)

    def launch_direct(self, item: LaunchRequest) -> DirectLaunch:
        return self.core.launch_direct(item)

    def start_idle(self, workspace: str) -> DirectLaunch:
        """Start a session in `workspace` with no first message, for
        `attach --new`. Record its job, so that `drop_empty` can remove the
        job if the session gets no message."""
        reason = self.core.refusal(workspace, None)
        if reason is not None:
            return DirectLaunch(reason=reason)
        item: LaunchRequest = {
            "host": self.ctx.host,
            "prompt": "",
            "workspace": workspace,
        }
        started = self._start(item, workspace, idle=True)
        if started.session is None:
            return DirectLaunch(
                job=started.handle,
                reason=started.reason
                or "no session reported; the session can run, do not retry",
            )
        self.core.link(started.session, None, item)
        if started.handle is not None:
            self.ctx.state.put(
                self._new_job_prefix() + started.handle,
                json.dumps({"session": started.session, "at": self.wall()}),
            )
        return DirectLaunch(session=started.session, job=started.handle)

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
        """One core tick (see `drivers.Ticker.tick`)."""
        return self.core.tick(self.before_tick)

    def restore(self) -> None:
        self.core.restore()

    def run(self, max_ticks: int | None = None) -> int:
        """The main loop of a launcher with only this driver."""
        group = alone(
            self.core,
            self.idle_exit,
            self.takeover,
            self.before_tick,
            self.installed,
            self.at_start,
        )
        return group.run(max_ticks)


def as_live(run: LocalRun) -> Live:
    if run.kind == "terminal":
        return Live(run.pid)
    if run.kind == "stopped":
        return Live(run.pid, True, run.short, stopped=True)
    return Live(run.pid, True, run.short)


def run_bg_trusting(
    argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None
) -> RunResult:
    """Run `claude --bg` as the launcher does. If Claude Code does not trust
    the workspace, run it again on a pseudo-terminal of this terminal, so that
    the user can answer the trust dialog of Claude Code (see "Trust" in the
    attach new session spec). The first run made no job (N-3)."""
    result = run_bg(argv, cwd, timeout, env)
    if result.returncode in (0, None) or UNTRUSTED not in result.output:
        return result
    if not attach.on_terminal():
        return result
    print(f"Claude Code does not trust {cwd}. It asks now.", flush=True)
    code, output = attach.run_on_terminal(argv, cwd, timeout, child_env(env))
    output = attach.ESCAPES.sub("", output).replace("\r", "")
    if code != 0 and launch_job_id(output) is None:
        # The output is the dialog, so its first line is not a reason. "No,
        # exit" in the dialog gives status 1 and no job.
        output = f"no job after the trust dialog of Claude Code (status {code})"
    return RunResult(code, output)
