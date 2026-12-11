"""The Claude Code adapter.

Claude Code keeps a session in `<config dir>/projects/<sanitized cwd>/`:
`<sid>.jsonl` is the transcript, and `<sid>/` holds subagent transcripts,
spilled tool results, and workflow files. File-history snapshots are in
`<config dir>/file-history/<sid>/`, and plan files in
`<config dir>/plans/<slug>.md`. The JSONL format is internal to Claude Code,
so this module reads only a few fields, and passes all records through
without change.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path, PurePath
from typing import IO, TYPE_CHECKING, Any, cast

from hyperspace_client.adapters import (
    LocalFile,
    LocalSession,
    aside_path,
    decode_segment,
    encode_segment,
)
from hyperspace_protocol import MAX_STATUS_EXCERPT, validate_session_id

if TYPE_CHECKING:
    from hyperspace_client.state import State

HARNESS = "claude-code"
TRANSCRIPT = "transcript.jsonl"


@dataclass(frozen=True)
class Job:
    """A Claude Code background job: `claude rm <short>` removes it."""

    short: str
    # The modification time of the job's state.json.
    mtime: float
    # The job's own id (`sessionId` in its state).
    own_id: str
    # The sessions whose transcripts the job can write (see
    # `ClaudeCode.writes`).
    candidates: tuple[str, ...] = ()
    # The job's worktree (`worktreePath` in its state), if it has one.
    worktree: str | None = None
    # The session that the job resumes (`resumeSessionId` in its state).
    resumes: str | None = None

    @property
    def session_id(self) -> str | None:
        """The session that the job writes, if that is beyond doubt: the only
        candidate, if it is the job's own id or the session in its state that
        it resumes. A candidate that comes only from `continued_from` can be
        out of date. Else None, and the job is never closed automatically."""
        if len(self.candidates) != 1:
            return None
        sid = self.candidates[0]
        return sid if sid in (self.own_id, self.resumes) else None


@dataclass(frozen=True)
class LocalRun:
    """The local state of a session on this host, for `hyperspace attach`."""

    # "running": a live background job; "stopped": a job with no live
    # process; "terminal": a live process that is not a background job.
    kind: str
    # The short id that `claude attach` takes, for a job.
    short: str | None = None
    pid: int | None = None


# Claude Code 2.1.301 writes the state.json of a new job with this state and
# detail. When the job's process starts, or fails before it starts, Claude
# Code changes them.
_JOB_START = ("working", "starting…")


@dataclass(frozen=True)
class JobStart:
    """The state of a background job just after `claude --bg`, from its
    state.json. The format is not a stable interface."""

    state: str
    detail: str

    @property
    def starting(self) -> bool:
        """True while the job's process has not started and has not failed."""
        return (self.state, self.detail) == _JOB_START

    @property
    def failed(self) -> bool:
        return self.state == "failed"


@dataclass(frozen=True)
class TimerChange:
    """A cron or a scheduled wakeup that a tool call made or removed in the
    Claude Code process of a session (see `timer_change`)."""

    timer: str
    # True if the tool call made the timer, False if it removed it.
    add: bool
    # The end of the record, in seconds since the epoch; None: no end.
    until: float | None = None


# Claude Code 2.1.301 clamps the delay of ScheduleWakeup to this range.
_WAKEUP_DELAY = (60.0, 3600.0)
# A one-shot cron or a wakeup runs only when the session is idle, so it can
# run a short time after its scheduled time.
_FIRE_SLACK = 300.0
# The text result of CronCreate, for example "Scheduled recurring job
# 7aaf9d08 (17,47 * * * *). ...".
_CRON_JOB = re.compile(r"\bjob ([A-Za-z0-9_-]+)")


def _number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _fire_time(value: object) -> float | None:
    """Convert a fire time of a tool result (milliseconds since the epoch)
    to seconds. Return None if the value is not a positive number."""
    ms = _number(value)
    return ms / 1000 if ms is not None and ms > 0 else None


def timer_change(payload: Mapping[str, Any], now: float) -> TimerChange | None:
    """The timer that the tool call of a PostToolUse payload made or removed,
    or None. A recurring cron of CronCreate stays until CronDelete or the end
    of the process. A one-shot cron and a wakeup of ScheduleWakeup fire
    once, so their records end a short time after the fire time.

    Claude Code 2.1.301 gives these tool results: CronCreate `{"id",
    "recurring", "nextFireAt"}`, and ScheduleWakeup `{"scheduledFor",
    "clampedDelaySeconds"}`, with the times in milliseconds since the epoch.
    A new wakeup replaces the wakeup before it."""
    tool = payload.get("tool_name")
    raw_input = payload.get("tool_input")
    tool_input: Mapping[str, Any] = (
        cast(Mapping[str, Any], raw_input) if isinstance(raw_input, dict) else {}
    )
    raw_response = payload.get("tool_response")
    response: Mapping[str, Any] = (
        cast(Mapping[str, Any], raw_response) if isinstance(raw_response, dict) else {}
    )
    if tool == "CronCreate":
        cron: object = response.get("id")
        if isinstance(raw_response, str):
            match = _CRON_JOB.search(raw_response)
            cron = match[1] if match else None
        if not isinstance(cron, str) or not cron:
            # A record that CronDelete cannot remove is better than no
            # record: it ends with the process.
            cron = f"?{payload.get('tool_use_id') or now}"
        until = None
        if response.get("recurring", tool_input.get("recurring")) is False:
            fire = _fire_time(response.get("nextFireAt"))
            until = None if fire is None else fire + _FIRE_SLACK
        return TimerChange(f"cron:{cron}", add=True, until=until)
    if tool == "CronDelete":
        cron = tool_input.get("id")
        if isinstance(cron, str) and cron:
            return TimerChange(f"cron:{cron}", add=False)
        return None
    if tool == "ScheduleWakeup":
        if tool_input.get("stop") is True:
            return TimerChange("wakeup", add=False)
        fire = _fire_time(response.get("scheduledFor"))
        if fire is None:
            low, high = _WAKEUP_DELAY
            delay = _number(tool_input.get("delaySeconds"))
            delay = high if delay is None else min(max(delay, low), high)
            fire = now + delay
        return TimerChange("wakeup", add=True, until=fire + _FIRE_SLACK)
    return None


def stale_timers(payload: Mapping[str, Any], timers: Iterable[str]) -> list[str]:
    """Return the records of `timers` that a Stop payload shows as gone.

    In Claude Code 2.1.301, `session_crons` lists the crons of the process
    at the end of the turn. A wakeup is a one-shot cron in this list, with
    an id that ScheduleWakeup does not give. So the records with no job id
    (the wakeup, and `cron:?...`) stay when the list has crons. An empty
    list removes all records. A missing list removes none."""
    raw = payload.get("session_crons")
    if not isinstance(raw, list):
        return []
    live: set[str] = set()
    for cron in cast(list[object], raw):
        if isinstance(cron, dict):
            cron_id = cast(dict[str, Any], cron).get("id")
            if isinstance(cron_id, str):
                live.add(f"cron:{cron_id}")
    if not live:
        # No entry has a string id: the form is not known, so keep all.
        return [] if raw else list(timers)
    return [
        timer
        for timer in timers
        if timer.startswith("cron:")
        and not timer.startswith("cron:?")
        and timer not in live
    ]


# A job directory name that cannot be read as an option.
_JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")

# Claude Code session ids are UUIDs. Other .jsonl files in a project
# directory (legacy agent-*.jsonl files, copies that Claude Code or
# Hyperspace set aside) do not match.
_SESSION_FILE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl"
)
_SIDE_DIRS = ("subagents", "tool-results", "workflows")
# The metadata keys that the server gets. Others are for the adapter.
_SERVER_KEYS = (
    "cwd",
    "title",
    "first_timestamp",
    "last_timestamp",
    "harness_version",
    "record_count",
    "links",
    "automation",
)


_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")
# The excerpt comes from the end of the transcript only.
_EXCERPT_WINDOW = 256 * 1024
# `effort` and `model` read at most this much of the end of a transcript.
_TURN_WINDOW = 16 * 1024 * 1024
# An effort level, for example `high`, and a model with an optional route,
# for example `openai:gpt-6.1-sol`. The values go to `claude --effort` and
# `claude --model`, thus they must not look like options.
_EFFORT = re.compile(r"[a-z]{1,16}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
# One line of `format_tail` for a tool call shows at most this much input.
_TOOL_SUMMARY = 100

# Record types that name a session but hold no conversation. Claude Code
# writes a transcript with only these records for the id of a background
# job. Then it copies the conversation of the session that the job continues
# into that transcript, or, in an older shape, the job writes its
# conversation into the transcript of that session. Any other record type,
# also an unknown one, makes a transcript a real session.
_NAME_RECORDS = frozenset({"ai-title", "agent-name", "custom-title"})
# A transcript larger than this is never a stub, and is not read to check.
STUB_MAX = 64 * 1024
# Record types of the conversation. `claude --resume` finds no conversation
# in a transcript that has none of them. Older Claude Code versions also
# wrote transcripts with only `summary` and `file-history-snapshot` records.
_MESSAGE_RECORDS = frozenset({"user", "assistant"})
# A job id names a directory in `<config dir>/jobs/`.
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Session id to the sessions whose transcripts have a `continued-in` record
# with that id (from `State.continued_from`).
ContinuedFrom = Mapping[str, Collection[str]]

# The security-guidance plugin reviews the change of a session in other
# sessions, which it starts with the Agent SDK and with no settings. Thus no
# Hyperspace hook runs in them, and nothing in their transcripts names the
# session that made the change. The first prompt of the first pass and of the
# second pass starts with one of these texts.
_REVIEW_PROMPTS = (
    "Review this change for security vulnerabilities.",
    "You previously flagged these candidate vulnerabilities",
)
# The `automation` metadata of these sessions.
SECURITY_REVIEW = "security-review"
# A changed file in a review prompt: an item of the "Changed files" list of
# the first pass, and the header of its diff in both passes.
_CHANGED_FILE = re.compile(r"^  - (.+)$")
_DIFF_HEADER = re.compile(r"^=== DIFF: (.+) ===$")
# The tools that change a file, with the input field that names the file.
_EDIT_TOOLS = {
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
}
# The search for the first prompt reads at most this much of a transcript.
_HEAD_MAX = 4 * 1024 * 1024
# The search for the start of a time window in a transcript goes back from
# the end in steps that start at this size and double.
_TAIL_STEP = 1024 * 1024


@dataclass(frozen=True)
class Edit:
    """A change to a file with an edit tool, by a session or its subagent."""

    path: str
    time: float
    session_id: str


def _session_id(value: object) -> str | None:
    """`value` if it is a valid session id, else None."""
    if not isinstance(value, str):
        return None
    try:
        return validate_session_id(value)
    except ValueError:
        return None


def _names_transcript(path: object, session_id: str) -> bool:
    """True if `path` is a path to the transcript file of the session."""
    return isinstance(path, str) and PurePath(path).name == f"{session_id}.jsonl"


def _read_state(path: Path) -> dict[str, Any] | None:
    """The object in a job's state.json, or None."""
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _stamp(path: Path) -> tuple[int, int, int]:
    """What changes when a file is written or replaced."""
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _replace(path: Path, data: bytes, seen: tuple[int, int, int]) -> bool:
    """Write `path` in one step (by rename), with the mode it had, if its
    `_stamp` is still `seen`. Return True if it wrote."""
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hyperspace-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if _stamp(path) != seen:
            Path(tmp).unlink()
            return False
        os.replace(tmp, path)
        return True
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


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


def _option_groups(args: list[str]) -> list[tuple[str, tuple[str, ...]]]:
    """`args` as options with their values. The values of an option are the
    arguments after it up to the next option, because an option can take a
    list of values. Arguments before the first option have the name ""."""
    groups: list[tuple[str, list[str]]] = []
    for arg in args:
        if arg.startswith("-") and arg != "-":
            name, eq, value = arg.partition("=")
            groups.append((name, [value] if eq else []))
        elif groups:
            groups[-1][1].append(arg)
        else:
            groups.append(("", [arg]))
    return [(name, tuple(values)) for name, values in groups]


def merge_options(saved: list[str], wanted: list[str]) -> list[str]:
    """Return `saved` with each option of `wanted` in place of the same
    option in it. Options of `saved` that `wanted` does not give stay. If
    nothing changes, return `saved` itself. Else the options of `wanted` come
    last, in their order, because `check_claude_args` makes sure that their
    last option takes no list of values."""
    old = _option_groups(saved)
    new = _option_groups(wanted)
    names = {name for name, _ in new}
    if all(
        [g for g in old if g[0] == name] == [g for g in new if g[0] == name]
        for name in names
    ):
        return saved
    out = [g for g in old if g[0] not in names] + new
    return [arg for name, values in out for arg in ((name,) if name else ()) + values]


def _last_turn_value(
    transcript: Path, key: str, pattern: re.Pattern[str]
) -> str | None:
    """The value of `key` in the last main-chain assistant record where it
    matches `pattern`, read back from the end of the transcript, at most
    `_TURN_WINDOW` bytes, or None."""
    try:
        with open(transcript, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            step = _TAIL_STEP
            while True:
                start = max(0, size - step)
                f.seek(start)
                data = f.read()
                if start:
                    data = data[data.find(b"\n") + 1 :]
                for record in reversed(_records(data)):
                    value = record.get(key)
                    if (
                        _is_assistant(record)
                        and isinstance(value, str)
                        and pattern.fullmatch(value)
                    ):
                        return value
                if start == 0 or step >= _TURN_WINDOW:
                    return None
                step = min(step * 4, _TURN_WINDOW)
    except OSError:
        return None


def _walk(root: Path) -> list[Path]:
    """The regular files below `root`, sorted. Symbolic links (to files or
    directories) are not followed, and every result is checked to be inside
    `root`."""
    real_root = root.resolve()
    found: list[Path] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(directory)
        dirnames[:] = sorted(d for d in dirnames if not (here / d).is_symlink())
        for name in filenames:
            path = here / name
            if path.is_symlink() or not path.is_file():
                continue
            if not path.resolve().is_relative_to(real_root):
                continue
            found.append(path)
    return sorted(found)


def default_config_dir() -> Path:
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(value) if value else Path.home() / ".claude"


def sanitize_path(path: str) -> str:
    """Match Claude Code 2.1.288, including its UTF-16 hash and 200-unit limit."""
    raw = path.encode("utf-16-le", errors="surrogatepass")
    units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
    encoded = "".join(chr(c) if c < 128 and chr(c).isalnum() else "-" for c in units)
    if len(encoded) <= 200:
        return encoded
    digest = 0
    for c in units:
        digest = (31 * digest + c) & 0xFFFFFFFF
    if digest >= 0x80000000:
        digest -= 0x100000000
    number = abs(digest)
    suffix = ""
    while number:
        number, digit = divmod(number, 36)
        suffix = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + suffix
    return encoded[:200] + "-" + (suffix or "0")


def _parse(line: bytes) -> dict[str, Any] | None:
    """The record on one transcript line, or None. An interrupted write can
    leave NUL bytes before a record on the same line, so leading NULs are
    ignored. (Python's JSON decoder reads leading NULs as UTF-32.)"""
    try:
        value = json.loads(line.lstrip(b"\x00"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _records(data: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in data.splitlines():
        if not line.strip():
            continue
        record = _parse(line)
        if record is not None:
            out.append(record)
    return out


def is_stub(data: bytes) -> bool:
    """True if `data` is at most `STUB_MAX` bytes, has records, and every
    line is a record that only names the session (see `_NAME_RECORDS`). A
    line that is not a record, or a record of another type, makes this
    False."""
    if len(data) > STUB_MAX:
        return False
    found = False
    for line in data.splitlines():
        if not line.strip():
            continue
        record = _parse(line)
        kind = record.get("type") if record is not None else None
        if not isinstance(kind, str) or kind not in _NAME_RECORDS:
            return False
        found = True
    return found


def _alive(record: dict[str, Any], proven: bool = False) -> bool:
    """True if the process of a live-session registry record runs. With
    `proven`, only if the record has a `procStart` that matches the start
    time of the process: a stale record whose pid is now another process
    must not count."""
    pid = record.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform != "linux":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        if sys.platform != "darwin":
            # The start time cannot be compared. A live or reused pid must
            # block a destructive move rather than count as stopped.
            return not proven
        # Claude Code 2.1.301 records this output, trimmed, as `procStart`.
        out = _ps(["-o", "lstart=", "-p", str(pid)])
        start = out.strip() if out is not None else ""
        if proven:
            return bool(start) and record.get("procStart") == start
        recorded = record.get("procStart")
        if recorded is None or recorded == start:
            return True
        # Only a recorded start time in the format of `ps` proves that the
        # pid is now another process.
        return not start or not _lstart(recorded)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    except OSError:
        return not proven
    # The process name (field 2) can contain spaces; the fields after
    # its closing parenthesis are fixed.
    fields = stat[stat.rfind(")") + 2 :].split()
    start = fields[19] if len(fields) > 19 else None
    if proven:
        return start is not None and record.get("procStart") == start
    return record.get("procStart") in (None, start)


def _lstart(value: object) -> bool:
    """True if `value` is a start time in the format of `ps -o lstart=` in
    the C locale, for example "Tue Dec  1 10:00:00 2026"."""
    if not isinstance(value, str):
        return False
    try:
        datetime.strptime(value, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return False
    return True


def _ps(args: list[str]) -> str | None:
    """The output of `ps` with these arguments, in the C locale and with
    times in UTC, or None if `ps` fails."""
    try:
        result = subprocess.run(
            ["ps", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _command_lines() -> list[list[str]] | None:
    """The arguments of each process in this pid domain, or None if they
    cannot be read. On macOS, `ps` joins the arguments with spaces, so an
    argument that contains a space becomes more than one argument."""
    if sys.platform == "darwin":
        out = _ps(["-axww", "-o", "args="])
        return None if out is None else [line.split() for line in out.splitlines()]
    if sys.platform != "linux":
        return None
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    lines: list[list[str]] = []
    for pid in pids:
        try:
            data = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        lines.append(data.decode(errors="replace").split("\0"))
    return lines


# The kinds of registry records that make `claude --bg --resume` start a copy.
_BG_KINDS = frozenset({"bg", "daemon-worker"})

# The registry statuses of a process that does not run a turn: "idle" after a
# turn, "waiting" while a question or a permission prompt waits for the user.
_IDLE_STATUSES = frozenset({"idle", "waiting"})

# The prompt of harness events: one or more blocks of channel events, task
# notifications or subagent messages, and nothing else. The prompt starts
# with an opening tag and ends with a closing tag. There is no repeated
# group, so a long prompt does not cause much backtracking.
_EVENT_PROMPT = re.compile(
    r"\s*(?:<channel\s[^>]*>|<task-notification>|<agent-message\s[^>]*>)"
    r".*(?:</channel>|</task-notification>|</agent-message>)\s*",
    re.DOTALL,
)


def event_prompt(prompt: object) -> bool:
    """True if the prompt of a UserPromptSubmit hook is a harness event and
    not a prompt from the user: a channel event, for example a message from
    another agent, or a notice that a background task ended. Claude Code
    2.1.301 also fires the hook for such an event that it adds to a turn
    that runs. The hook payload does not give the origin of the prompt; the
    transcript record has it in `origin.kind`."""
    return isinstance(prompt, str) and _EVENT_PROMPT.fullmatch(prompt) is not None


def _pid_domain() -> str:
    """The pid domain of this process, as Claude Code 2.1.301 computes it for
    the records of its live-session registry. A pid domain is a machine and a
    pid namespace on it."""
    if sys.platform == "win32":
        return f"linux:{socket.gethostname().lower()}"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform != "linux":
        return "linux"
    try:
        machine = Path("/etc/machine-id").read_text().strip()
    except OSError:
        machine = ""
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        namespace = ""
    return f"linux:{machine}:{namespace}"


def _ancestors() -> set[int]:
    """The pids of this process and of its parent processes."""
    if sys.platform == "darwin":
        return _ps_ancestors()
    if sys.platform != "linux":
        return {os.getpid(), os.getppid()}
    out: set[int] = set()
    pid = os.getpid()
    while pid > 0 and pid not in out:
        out.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat[stat.rfind(")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def _ps_ancestors() -> set[int]:
    """As `_ancestors`, from the parent pids that `ps` gives. If `ps` fails,
    only this process and its parent."""
    out = {os.getpid(), os.getppid()}
    listing = _ps(["-ax", "-o", "pid=,ppid="])
    if listing is None:
        return out
    parents: dict[int, int] = {}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 2 and all(f.isdigit() for f in fields):
            parents[int(fields[0])] = int(fields[1])
    pid = os.getppid()
    while pid in parents:
        pid = parents[pid]
        if pid <= 0 or pid in out:
            break
        out.add(pid)
    return out


def _time(value: object) -> float | None:
    """The POSIX time of a record timestamp, or None."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def review_paths(text: str, cwd: str) -> list[str]:
    """The absolute paths of the files that a review prompt names. The prompt
    gives them relative to the review's working directory."""
    found: dict[str, None] = {}
    in_list = False
    for line in text.splitlines():
        if line.startswith("Changed files"):
            in_list = True
            continue
        item = _CHANGED_FILE.match(line) if in_list else None
        in_list = item is not None
        header = item or _DIFF_HEADER.match(line)
        if header is not None:
            found[os.path.normpath(os.path.join(cwd, header.group(1).strip()))] = None
    return list(found)


def child_metadata(record: dict[str, Any]) -> dict[str, Any]:
    """The metadata that the first prompt of a session gives: for a review of
    the security-guidance plugin, `automation`, and for the search of its
    parent, `_review_start` (a POSIX time) and `_review_paths`. Empty for
    other sessions."""
    entry = record.get("entrypoint")
    if not isinstance(entry, str) or not entry.startswith("sdk-"):
        return {}
    text = _text(record)
    if not text.startswith(_REVIEW_PROMPTS):
        return {}
    meta: dict[str, Any] = {"automation": SECURITY_REVIEW}
    cwd, start = record.get("cwd"), _time(record.get("timestamp"))
    if isinstance(cwd, str) and os.path.isabs(cwd) and start is not None:
        meta["_review_start"] = start
        meta["_review_paths"] = review_paths(text, cwd)
    return meta


def _first_time(f: IO[bytes], offset: int, limit: int) -> float | None:
    """The time of the first record with a timestamp after `offset` (from the
    start of the next line), in at most `limit` bytes, or None."""
    f.seek(offset)
    if offset:
        f.readline()
    read = 0
    while read < limit:
        line = f.readline()
        if not line:
            return None
        read += len(line)
        record = _parse(line)
        found = _time(record.get("timestamp")) if record is not None else None
        if found is not None:
            return found
    return None


def _lines_since(path: Path, since: float) -> Iterator[bytes]:
    """The complete lines of a transcript from a point before the time
    `since`. Records are in time order, so the search goes back from the end
    until it finds a record older than `since`, and does not read the start
    of a long transcript."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        step = _TAIL_STEP
        start = max(0, size - step)
        while start > 0:
            found = _first_time(f, start, step)
            if found is not None and found < since:
                break
            step *= 2
            start = max(0, size - step)
        f.seek(start)
        if start:
            f.readline()
        for line in f:
            if line.endswith(b"\n"):
                yield line


def _edits_in(
    lines: Iterable[bytes], since: float, until: float, session_id: str
) -> list[Edit]:
    """The file changes in the lines of one transcript: the edit tool calls
    from `since` to `until` whose tool result comes later in the lines and
    is not an error. A failed edit, an edit that the user rejected, and an
    edit that a permission check or a hook refused all have `is_error`. A
    call with no result (interrupted) does not count."""
    calls: dict[str, tuple[str, float]] = {}
    out: list[Edit] = []
    for line in lines:
        if b'"tool_use"' not in line and b'"tool_result"' not in line:
            continue
        record = _parse(line)
        if record is None:
            continue
        when = _time(record.get("timestamp"))
        for block in _blocks(record):
            kind = block.get("type")
            if kind == "tool_result":
                call = calls.pop(str(block.get("tool_use_id")), None)
                if call is not None and block.get("is_error") is not True:
                    out.append(Edit(call[0], call[1], session_id))
                continue
            field = _EDIT_TOOLS.get(str(block.get("name")))
            raw: Any = block.get("input")
            if kind != "tool_use" or field is None or not isinstance(raw, dict):
                continue
            if record.get("type") != "assistant":
                continue
            if when is None or not since <= when <= until:
                continue
            target: Any = raw.get(field)  # pyright: ignore[reportUnknownMemberType]
            if isinstance(target, str) and os.path.isabs(target):
                calls[str(block.get("id"))] = (os.path.normpath(target), when)
    return out


def is_prompt(record: dict[str, Any]) -> bool:
    """True for a user record that is a prompt: not a tool result, not a
    meta record, not a compaction summary."""
    if record.get("type") != "user" or record.get("isSidechain"):
        return False
    if record.get("isMeta") or record.get("isCompactSummary"):
        return False
    if "toolUseResult" in record:
        return False
    message = record.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        items: list[Any] = content  # pyright: ignore[reportUnknownVariableType]
        return bool(items) and not any(
            isinstance(i, dict) and i.get("type") == "tool_result"  # pyright: ignore[reportUnknownMemberType]
            for i in items
        )
    return False


def _blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The content blocks of a record's message. A string content is one
    text block."""
    message = record.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    items: list[Any] = content  # pyright: ignore[reportUnknownVariableType]
    return [i for i in items if isinstance(i, dict)]


def _text(record: dict[str, Any]) -> str:
    """The text blocks of a record, without thinking blocks."""
    return "\n".join(
        str(b["text"])
        for b in _blocks(record)
        if b.get("type") == "text" and isinstance(b.get("text"), str)
    ).strip()


def _is_assistant(record: dict[str, Any]) -> bool:
    return record.get("type") == "assistant" and not record.get("isSidechain")


def _tool_line(block: dict[str, Any]) -> str:
    raw: Any = block.get("input")
    summary = ""
    if isinstance(raw, dict):
        fields: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
        values = [str(v) for v in fields.values() if isinstance(v, str | int)]
        summary = " ".join(" ".join(values).split())
    if len(summary) > _TOOL_SUMMARY:
        summary = summary[: _TOOL_SUMMARY - 1] + "…"
    return f"  [tool] {block.get('name', '?')} {summary}".rstrip()


def tool_calls(record: dict[str, Any]) -> int:
    """The number of tool_use blocks in an assistant record."""
    if record.get("type") != "assistant" or record.get("isSidechain"):
        return 0
    message = record.get("message")
    if not isinstance(message, dict):
        return 0
    content = message.get("content")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(content, list):
        return 0
    items: list[Any] = content  # pyright: ignore[reportUnknownVariableType]
    return sum(
        1
        for i in items
        if isinstance(i, dict) and i.get("type") == "tool_use"  # pyright: ignore[reportUnknownMemberType]
    )


class ClaudeCode:
    harness = HARNESS

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = config_dir or default_config_dir()
        self._unstick_declined: dict[str, str] = {}

    # --- Discovery -----------------------------------------------------------

    def discover(self) -> list[LocalSession]:
        projects = self.config_dir / "projects"
        if not projects.is_dir():
            return []
        out: list[LocalSession] = []
        for project in sorted(projects.iterdir()):
            if not project.is_dir():
                continue
            for path in sorted(project.iterdir()):
                if _SESSION_FILE.fullmatch(path.name) and path.is_file():
                    out.append(LocalSession(HARNESS, path.stem, path))
        return out

    def session_for_transcript(self, path: Path) -> LocalSession | None:
        if not _SESSION_FILE.fullmatch(path.name):
            return None
        return LocalSession(HARNESS, path.stem, path)

    def project_dir(self, workspace: str) -> Path:
        return self.config_dir / "projects" / sanitize_path(workspace)

    # --- Restore -------------------------------------------------------------

    transcript_rel = TRANSCRIPT
    restores_children = False

    def restore_target(self, session_id: str, workspace: str) -> Path:
        return self.project_dir(workspace) / f"{session_id}.jsonl"

    def restore_path(self, target: Path, rel_path: str) -> Path | None:
        return self.local_path(target.with_suffix(""), rel_path)

    @staticmethod
    def is_tool_result(rel_path: str) -> bool:
        return rel_path.startswith("tool-results/")

    @staticmethod
    def is_stub_data(data: bytes) -> bool:
        return is_stub(data)

    @staticmethod
    def prepare_restore(
        session_id: str, workspace: str, files: dict[str, bytes], force: bool
    ) -> None:
        return None

    @staticmethod
    def arrival_paths(target: Path) -> dict[str, str]:
        return {
            "target_tool_results": str(target.with_suffix("") / "tool-results") + "/"
        }

    @staticmethod
    def resume_argv(session_id: str) -> list[str]:
        return ["claude", "--resume", session_id]

    # --- Fork ----------------------------------------------------------------

    branch_logs: tuple[str, ...] = ()

    @classmethod
    def fork_log(cls, rel_path: str, data: bytes, old_id: str, new_id: str) -> bytes:
        if rel_path.endswith(".jsonl"):
            return cls.fork_records(data, old_id, new_id)
        return data

    @staticmethod
    def fork_metadata(source: dict[str, Any]) -> dict[str, Any]:
        return {}

    @staticmethod
    def local_children(session_id: str) -> list[str]:
        return []

    def backup_workspace(self, session: LocalSession, recorded: str | None) -> str:
        return recorded or self.first_cwd(session) or str(Path.cwd())

    def prepare_send(self, session_id: str) -> None:
        pass

    @staticmethod
    def move_aside(transcript: Path, state: State) -> list[tuple[Path, Path]]:
        """Rename the transcript. The side files stay: they do not make the
        session resumable."""
        target = aside_path(transcript, time.time_ns())
        os.rename(transcript, target)
        state.forget_cursor(transcript)
        return [(transcript, target)]

    # --- Files ---------------------------------------------------------------

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        """The files of a session. Transcript content can name files (the
        plan slug), so every path is checked to stay in its directory, and
        symbolic links are not followed."""
        out = [LocalFile(TRANSCRIPT, "log", session.transcript)]
        side = session.transcript.with_suffix("")
        for sub in _SIDE_DIRS:
            root = side / sub
            if not root.is_dir() or root.is_symlink():
                continue
            for path in _walk(root):
                parts = path.relative_to(side).parts
                rel = "/".join(encode_segment(p) for p in parts)
                kind = (
                    "log" if sub == "subagents" and path.suffix == ".jsonl" else "blob"
                )
                out.append(LocalFile(rel, kind, path))
        history = self.config_dir / "file-history" / session.session_id
        if history.is_dir() and not history.is_symlink():
            for path in sorted(history.iterdir()):
                if path.is_file() and not path.is_symlink():
                    rel = f"file-history/{encode_segment(path.name)}"
                    out.append(LocalFile(rel, "blob", path))
        plan = self.plan_file(metadata.get("_slug"))
        if plan is not None:
            out.append(LocalFile(f"plans/{encode_segment(plan.name)}", "blob", plan))
        return out

    def plan_file(self, slug: object) -> Path | None:
        """The plan file for a slug from the transcript, or None. The slug
        must be a plain file name: a slug such as `../x` must not name a
        file outside the plans directory."""
        if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
            return None
        plans = self.config_dir / "plans"
        plan = plans / f"{slug}.md"
        if not plan.is_file() or plan.is_symlink():
            return None
        if plan.resolve().parent != plans.resolve():
            return None
        return plan

    def local_path(self, session_dir: Path, rel_path: str) -> Path | None:
        """The local path for a session file path, for a session whose
        transcript is `session_dir.with_suffix('.jsonl')`. None for a file
        that this adapter does not restore.

        The path comes from the server, so it is checked: no empty, `.`, or
        `..` segments, no `/` in a decoded segment, and the result (after
        symbolic links) must be inside the directory for its kind."""
        parts = [decode_segment(p) for p in rel_path.split("/")]
        if any(p in ("", ".", "..") or "/" in p or "\x00" in p for p in parts):
            return None
        if rel_path == TRANSCRIPT:
            base, path = session_dir.parent, session_dir.with_suffix(".jsonl")
        elif parts[0] in _SIDE_DIRS:
            base, path = session_dir, session_dir.joinpath(*parts)
        elif parts[0] == "file-history" and len(parts) == 2:
            base = self.config_dir / "file-history" / session_dir.name
            path = base / parts[1]
        elif parts[0] == "plans" and len(parts) == 2:
            base = self.config_dir / "plans"
            path = base / parts[1]
        else:
            return None
        if not path.resolve().is_relative_to(base.resolve()):
            return None
        return path

    # --- Content ---------------------------------------------------------------

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        if rel_path.endswith(".jsonl"):
            return data.rfind(b"\n") + 1
        return len(data)

    def activity(self, rel_path: str, data: bytes) -> int:
        if rel_path != TRANSCRIPT:
            return 0
        total = 0
        for record in _records(data):
            if is_prompt(record):
                total += 1
            total += tool_calls(record)
        return total

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        if rel_path != TRANSCRIPT:
            return metadata
        meta = dict(metadata)
        links: dict[str, str] = dict(meta.get("links") or {})
        for r in _records(data):
            meta["record_count"] = int(meta.get("record_count", 0)) + 1
            ts = r.get("timestamp")
            if isinstance(ts, str):
                meta.setdefault("first_timestamp", ts)
                meta["last_timestamp"] = ts
            if isinstance(r.get("cwd"), str):
                meta["cwd"] = r["cwd"]
            if isinstance(r.get("version"), str):
                meta["harness_version"] = r["version"]
            if isinstance(r.get("slug"), str):
                meta["_slug"] = r["slug"]
            kind = r.get("type")
            if kind == "custom-title" and isinstance(r.get("customTitle"), str):
                meta["_custom_title"] = r["customTitle"]
            elif kind == "ai-title" and isinstance(r.get("aiTitle"), str):
                meta["_ai_title"] = r["aiTitle"]
            elif kind == "continued-in" and isinstance(
                r.get("continuedInSessionId"), str
            ):
                links["continued_in"] = r["continuedInSessionId"]
            forked = r.get("forkedFrom")
            if isinstance(forked, dict) and isinstance(forked.get("sessionId"), str):  # pyright: ignore[reportUnknownMemberType]
                links["forked_from"] = str(forked["sessionId"])  # pyright: ignore[reportUnknownArgumentType]
        title = meta.get("_custom_title") or meta.get("_ai_title")
        if title:
            meta["title"] = str(title)[:500]
        if links:
            meta["links"] = links
        return meta

    @staticmethod
    def server_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
        return {k: metadata[k] for k in _SERVER_KEYS if k in metadata}

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        return {}

    def first_cwd(self, session: LocalSession) -> str | None:
        try:
            with open(session.transcript, "rb") as f:
                for _, line in zip(range(200), f, strict=False):
                    record = _parse(line)
                    if record is not None and isinstance(record.get("cwd"), str):
                        return str(record["cwd"])
        except OSError:
            return None
        return None

    def classify(self, session: LocalSession) -> dict[str, Any] | None:
        """The metadata from the first prompt of a session (see
        `child_metadata`), or None if the transcript has no prompt yet. A
        transcript with no prompt in its first `_HEAD_MAX` bytes is not a
        review, so the search stops there."""
        read = 0
        try:
            with open(session.transcript, "rb") as f:
                while read < _HEAD_MAX:
                    line = f.readline()
                    if not line.endswith(b"\n"):
                        return None
                    read += len(line)
                    record = _parse(line)
                    if record is not None and is_prompt(record):
                        return child_metadata(record)
        except OSError:
            return None
        return {}

    def edits(self, since: float, until: float) -> list[Edit]:
        """The file changes with an edit tool, from the time `since` to
        `until`, in the transcripts on this host: of the main agents and of
        their subagents (see `_edits_in`). A transcript that did not change
        after `since` is not read, and of the others only the end (see
        `_lines_since`)."""
        out: list[Edit] = []
        for session in self.discover():
            paths = [session.transcript]
            subagents = session.transcript.with_suffix("") / "subagents"
            if subagents.is_dir() and not subagents.is_symlink():
                paths += [p for p in _walk(subagents) if p.suffix == ".jsonl"]
            for path in paths:
                try:
                    if path.stat().st_mtime < since:
                        continue
                    lines = list(_lines_since(path, since))
                except OSError:
                    continue
                out += _edits_in(lines, since, until, session.session_id)
        return out

    def is_stub(self, session: LocalSession) -> bool:
        """True if the transcript only names the session (see `is_stub`).
        False if the file is large or cannot be read."""
        try:
            with open(session.transcript, "rb") as f:
                data = f.read(STUB_MAX + 1)
        except OSError:
            return False
        return is_stub(data)

    def has_messages(self, session: LocalSession) -> bool:
        """True if the transcript has a message of the conversation, so that
        `claude --resume` can continue it. False if the file cannot be
        read."""
        try:
            with open(session.transcript, "rb") as f:
                for line in f:
                    record = _parse(line)
                    if record is not None and record.get("type") in _MESSAGE_RECORDS:
                        return True
        except OSError:
            pass
        return False

    # --- Teleport support -------------------------------------------------------

    def find_transcripts(self, session_id: str) -> list[Path]:
        """Every resumable copy of a session on this host."""
        return self.transcript_index().get(session_id, [])

    def transcript_index(self) -> dict[str, list[Path]]:
        """Every resumable transcript on this host, by session id, from one
        scan of the project directories."""
        index: dict[str, list[Path]] = {}
        for session in self.discover():
            try:
                if session.transcript.stat().st_size == 0:
                    continue
            except OSError:
                continue
            index.setdefault(session.session_id, []).append(session.transcript)
        return index

    def live_processes(
        self, continued_from: ContinuedFrom | None = None
    ) -> list[list[str]]:
        """For each live Claude Code process on this host, the ids of the
        sessions whose transcripts it can write. This is the rule of
        `is_running`: the process's registry id, the ids in its job's state,
        and the sessions that continued in its registry id (from
        `continued_from`). Invalid ids are left out, because the server
        refuses a heartbeat with one."""
        sessions = self.config_dir / "sessions"
        if not sessions.is_dir():
            return []
        out: list[list[str]] = []
        for path in sorted(sessions.glob("*.json")):
            try:
                record: dict[str, Any] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or not _alive(record):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            own = record.get("sessionId")
            candidates: list[object] = [own]
            candidates += sorted(self._job_sessions(record.get("jobId")))
            if isinstance(own, str):
                candidates += sorted((continued_from or {}).get(own, ()))
            ids: list[str] = []
            for candidate in candidates:
                sid = _session_id(candidate)
                if sid is not None and sid not in ids:
                    ids.append(sid)
            if ids:
                out.append(ids)
        return out

    def local_runs(
        self, continued_from: ContinuedFrom | None = None
    ) -> dict[str, LocalRun]:
        """The `LocalRun` of each session that a live process or a job on this
        host can write (the rule of `live_processes`). A live job whose
        session is known (`Job.session_id`) applies only to that session. If
        more than one applies to a session, a live background job comes
        before a live process of another kind, and both come before a job
        with no live process."""
        out: dict[str, LocalRun] = {}
        sessions = self.config_dir / "sessions"
        paths = sorted(sessions.glob("*.json")) if sessions.is_dir() else []
        for path in paths:
            try:
                record: dict[str, Any] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or not _alive(record):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            own = record.get("sessionId")
            job = record.get("jobId")
            pid = record.get("pid")
            if record.get("kind") in _BG_KINDS and isinstance(job, str):
                if not _JOB_NAME.fullmatch(job):
                    continue
                run = LocalRun("running", job, pid)
            else:
                run = LocalRun("terminal", None, pid)
            known = self.job(run.short, continued_from) if run.short else None
            candidates: list[object]
            if known is not None and known.session_id is not None:
                # A job that continued in another session keeps the id of its
                # first session, which it does not write.
                candidates = [known.session_id]
            else:
                candidates = [own, *sorted(self._job_sessions(job))]
                if isinstance(own, str):
                    candidates += sorted((continued_from or {}).get(own, ()))
            for candidate in candidates:
                sid = _session_id(candidate)
                if sid is None:
                    continue
                if sid not in out or (
                    run.kind == "running" and out[sid].kind != "running"
                ):
                    out[sid] = run
        for found in self.jobs(continued_from):
            for sid in found.candidates:
                out.setdefault(sid, LocalRun("stopped", found.short))
        return out

    def live_sessions(self, continued_from: ContinuedFrom | None = None) -> list[str]:
        """The ids of the sessions that a live Claude Code process on this
        host can write (see `live_processes`)."""
        live: list[str] = []
        for ids in self.live_processes(continued_from):
            live += [sid for sid in ids if sid not in live]
        return live

    def is_running(self, session_id: str) -> bool:
        """True if a live Claude Code process on this host can write the
        session's transcript.

        Claude Code writes `<config dir>/sessions/<pid>.json` for each
        process, with the session id and the process start time (on Linux,
        field 22 of /proc/<pid>/stat; on macOS, the `ps -o lstart=` output),
        so a reused pid does not count. A background job
        can register under its own id and write the transcript of the
        session that it continues. Thus a process also counts if its job's
        state names the session, or if the session's transcript records
        that it continued in the process's session id."""
        return self._runs(session_id, links=True)

    def own_process_runs(self, session_id: str) -> bool:
        """As `is_running`, but a process under an id that the session
        continued in does not count. Thus a job that copied the conversation
        of the session into the transcript of its own id does not make the
        session run."""
        return self._runs(session_id, links=False)

    def unreadable_job(self, session_id: str) -> Path | None:
        """The state file of the job directory of the session's own id, if
        the file has no valid session id, else None. A write that a crash
        stopped can leave the file full of NUL bytes. The launcher then
        cannot remove the job, and Claude Code 2.1.301 `claude --bg --resume`
        of the session starts a copy because it cannot read the saved
        state."""
        path = self.config_dir / "jobs" / session_id[:8] / "state.json"
        if not path.is_file():
            return None
        record = _read_state(path)
        if record is not None and _session_id(record.get("sessionId")) is not None:
            return None
        return path

    def foreign_registrations(self, session_id: str) -> list[Path]:
        """The registry records of the session's background processes from
        another pid domain (another container or another machine). This host
        cannot check those processes. Claude Code 2.1.301 counts each such
        record as live and never removes it. So `claude --bg --resume` of the
        session starts a copy."""
        sessions = self.config_dir / "sessions"
        if not sessions.is_dir():
            return []
        domain = _pid_domain()
        found: list[Path] = []
        for path in sorted(sessions.glob("*.json")):
            try:
                record: dict[str, Any] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            other = record.get("pidDomain")
            if (
                record.get("sessionId") == session_id
                and record.get("kind") in _BG_KINDS
                and isinstance(other, str)
                and other != domain
            ):
                found.append(path)
        return found

    def attached(self, names: Collection[str]) -> bool:
        """True if a `claude attach` client of the job runs in this pid
        domain: a process whose command line has `attach` and then one of
        `names` (the job name or a session id of the job). Claude Code 2.1.301
        records an attached client nowhere else. If the client cannot read
        the command lines, an attached client cannot be excluded."""
        lines = _command_lines()
        if lines is None:
            return True
        wanted = set(names)
        return any(
            arg == "attach" and name in wanted
            for args in lines
            for arg, name in pairwise(args)
        )

    def idle_since(self, session_id: str) -> tuple[str, float] | None:
        """The job name of the session's own live background process, and the
        time (seconds since the epoch) when its turn ended or started to wait
        for the user. None if no such process is idle. Claude Code 2.1.301
        sets `status` in the registry record to "busy" during a turn, to
        "idle" after it, and to "waiting" while a question or a permission
        prompt shows, with `statusUpdatedAt` in milliseconds. A resume shows
        an open question as declined, and the user answers it in text."""
        sessions = self.config_dir / "sessions"
        if not sessions.is_dir():
            return None
        for path in sorted(sessions.glob("*.json")):
            try:
                record: dict[str, Any] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            job = record.get("jobId")
            since = record.get("statusUpdatedAt")
            if (
                record.get("sessionId") == session_id
                and record.get("kind") in _BG_KINDS
                and record.get("status") in _IDLE_STATUSES
                and isinstance(job, str)
                and _JOB_NAME.fullmatch(job)
                and isinstance(since, int | float)
                and not isinstance(since, bool)
                and _alive(record, proven=True)
            ):
                return job, since / 1000
        return None

    def _runs(self, session_id: str, links: bool) -> bool:
        sessions = self.config_dir / "sessions"
        if not sessions.is_dir():
            return False
        continued: set[str] | None = None
        for path in sessions.glob("*.json"):
            try:
                record: dict[str, Any] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or not _alive(record):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            if record.get("sessionId") == session_id:
                return True
            if session_id in self._job_sessions(record.get("jobId")):
                return True
            if not links:
                continue
            if continued is None:
                continued = self.continued_in(session_id)
            if record.get("sessionId") in continued:
                return True
        return False

    def _job_sessions(self, job_id: object) -> set[str]:
        """The session ids in the state of a background job: its own id, and
        the id of the session that it resumes."""
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            return set()
        try:
            state = json.loads(
                (self.config_dir / "jobs" / job_id / "state.json").read_text()
            )
        except (OSError, ValueError):
            return set()
        if not isinstance(state, dict):
            return set()
        fields: dict[str, Any] = state  # pyright: ignore[reportUnknownVariableType]
        return {
            v
            for k in ("sessionId", "resumeSessionId")
            if isinstance(v := fields.get(k), str)
        }

    def continued_in(self, session_id: str, last: bool = False) -> set[str]:
        """The ids in the `continued-in` records of the session's local
        transcripts. With `last`, only the id of the last such record of
        each transcript."""
        found: set[str] = set()
        for transcript in self.find_transcripts(session_id):
            latest: str | None = None
            try:
                with open(transcript, "rb") as f:
                    for line in f:
                        if b'"continued-in"' not in line:
                            continue
                        record = _parse(line)
                        if record is None or record.get("type") != "continued-in":
                            continue
                        target = record.get("continuedInSessionId")
                        if isinstance(target, str):
                            latest = target
                            if not last:
                                found.add(target)
            except OSError:
                continue
            if last and latest is not None:
                found.add(latest)
        return found

    def jobs(self, continued_from: ContinuedFrom | None = None) -> list[Job]:
        """The background jobs on this host, from
        `<config dir>/jobs/<short>/state.json`. Claude Code says that this file
        is not a stable interface, so a job with an unexpected name or no
        valid session id is left out."""
        jobs = self.config_dir / "jobs"
        if not jobs.is_dir():
            return []
        out: list[Job] = []
        for path in sorted(jobs.glob("*/state.json")):
            job = self.job(path.parent.name, continued_from)
            if job is not None:
                out.append(job)
        return out

    def job(
        self, short: str, continued_from: ContinuedFrom | None = None
    ) -> Job | None:
        """The background job `short` (see `jobs`), or None."""
        # The name goes to `claude rm` as an argument.
        if not _JOB_NAME.fullmatch(short):
            return None
        path = self.config_dir / "jobs" / short / "state.json"
        record = _read_state(path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        own = _session_id(record.get("sessionId")) if record else None
        if record is None or own is None:
            return None
        resumes = record.get("resumeSessionId")
        candidates = self.writes(
            own, resumes, continued_from, record.get("linkScanPath")
        )
        # Any value other than empty counts, so that the launcher never
        # removes a job that can have a worktree.
        worktree = record.get("worktreePath")
        return Job(
            short,
            mtime,
            own,
            candidates,
            str(worktree) if worktree else None,
            _session_id(resumes),
        )

    def job_names(self) -> set[str]:
        """The names of the job directories now, for `new_job`."""
        try:
            return {p.name for p in (self.config_dir / "jobs").iterdir()}
        except OSError:
            return set()

    def new_job(self, before: Collection[str], session_id: str) -> str | None:
        """The job that a `claude --bg --resume <session_id>` made after
        `job_names` gave `before`: the one new job directory, or else the one
        new job whose state names the session. None if that is not known."""
        new = sorted(
            name for name in self.job_names() - set(before) if _JOB_NAME.fullmatch(name)
        )
        if len(new) > 1:
            new = [name for name in new if session_id in self._job_sessions(name)]
        return new[0] if len(new) == 1 else None

    def job_start(self, short: str) -> JobStart | None:
        """The start of the job `short`, from its state.json. None if the file
        or its `state` field is missing."""
        record = _read_state(self.config_dir / "jobs" / short / "state.json")
        state = record.get("state") if record else None
        if record is None or not isinstance(state, str):
            return None
        detail = record.get("detail")
        return JobStart(state, detail if isinstance(detail, str) else "")

    def writes(
        self,
        own: str,
        resumes: object = None,
        continued_from: ContinuedFrom | None = None,
        link: object = None,
    ) -> tuple[str, ...]:
        """The sessions whose transcripts a process or a job with the id `own`
        can write. With exactly one candidate, that is the session. With none
        or more than one, the session is not known: a stale or missing
        `continued_from` cannot show which one it is.

        If `resumes` (the `resumeSessionId` of the job's state) is a session
        id other than `own`, it is the only candidate. Claude Code sets it to
        the session that the job writes: the session that an older job shape
        continues, and the new session after a `/clear` or `/resume` in the
        job. The job's own id can keep a conversation from before that
        change, or from a `claude --resume` in a terminal, but the job does
        not write it. If `link` (the `linkScanPath` of the job's state) is
        present and names a different transcript, there is no candidate.

        Else, if `own` has a local transcript with a conversation, the only
        candidate is `own`. A job that `/background` makes copies the
        conversation of the session into the transcript of its own id and
        continues there, so the sessions that continued in `own` do not
        count. Else the candidates are the sessions that continued in `own`.
        A `resumes` that is not a session id gives no candidates."""
        if resumes is not None:
            resumed = _session_id(resumes)
            if resumed is None:
                return ()
            if resumed != own:
                if link is not None and not _names_transcript(link, resumed):
                    return ()
                return (resumed,)
        if self._has_conversation(own):
            return (own,)
        candidates: list[str] = []
        for value in sorted((continued_from or {}).get(own, ())):
            sid = _session_id(value)
            if sid is not None and sid != own and sid not in candidates:
                candidates.append(sid)
        return tuple(candidates)

    def resolve(
        self, session_id: str, continued_from: ContinuedFrom | None = None
    ) -> str | None:
        """The session whose transcript the Claude Code process of this
        environment writes, from its session id (`CLAUDE_CODE_SESSION_ID`, or
        the session of a hook). In a background job, that id can be the job's
        own id. Only in the job that runs this process (`current_job`) does
        the id change, to the one session from `writes` for the job's own id.
        None if that job has no candidate or more than one, or if its state
        has no valid own id. Else the id does not change."""
        state = self.current_job()
        if state is None or session_id not in (
            state.get("sessionId"),
            state.get("resumeSessionId"),
        ):
            return session_id
        # The candidates come from the job's own id, also if the process
        # names the session that the job resumes.
        own = _session_id(state.get("sessionId"))
        if own is None:
            return None
        candidates = self.writes(
            own, state.get("resumeSessionId"), continued_from, state.get("linkScanPath")
        )
        return candidates[0] if len(candidates) == 1 else None

    def current_job(self) -> dict[str, Any] | None:
        """The state of the background job that runs this process, or None.
        `CLAUDE_JOB_DIR` names the job. Its value can be stale, for example in
        a process that a job started and that outlives the job. Thus a live
        registry record of this process or of a parent process must also
        name the job, with a `procStart` that matches the start time of that
        process."""
        job_dir = os.environ.get("CLAUDE_JOB_DIR")
        sessions = self.config_dir / "sessions"
        if not job_dir or not sessions.is_dir():
            return None
        short = Path(job_dir).name
        if not _JOB_ID.fullmatch(short):
            return None
        ancestors = _ancestors()
        for path in sessions.glob("*.json"):
            try:
                record: dict[str, Any] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if (
                isinstance(record, dict)  # pyright: ignore[reportUnnecessaryIsInstance]
                and record.get("jobId") == short
                and record.get("pid") in ancestors
                and _alive(record, proven=True)
            ):
                return _read_state(self.config_dir / "jobs" / short / "state.json")
        return None

    def _has_conversation(self, session_id: str) -> bool:
        """True if a local transcript of the session is not empty and not a
        stub."""
        name = f"{session_id}.jsonl"
        projects = self.config_dir / "projects"
        if not _SESSION_FILE.fullmatch(name) or not projects.is_dir():
            return False
        for project in projects.iterdir():
            transcript = project / name
            try:
                if transcript.stat().st_size == 0:
                    continue
            except OSError:
                continue
            if not self.is_stub(LocalSession(HARNESS, session_id, transcript)):
                return True
        return False

    # --- Status ------------------------------------------------------------------

    @staticmethod
    def in_flight() -> int:
        """The number of tasks that run in this background job: shells,
        subagents, Monitors and crons. A hook process has the job's
        environment. Claude Code says that the job state is not a stable
        interface, so a missing variable, file or field gives 0."""
        job_dir = os.environ.get("CLAUDE_JOB_DIR")
        if not job_dir:
            return 0
        try:
            state: Any = json.loads((Path(job_dir) / "state.json").read_text())
        except (OSError, ValueError):
            return 0
        if not isinstance(state, dict):
            return 0
        flight: Any = state.get("inFlight")  # pyright: ignore[reportUnknownMemberType]
        if not isinstance(flight, dict):
            return 0
        tasks: Any = flight.get("tasks")  # pyright: ignore[reportUnknownMemberType]
        return tasks if type(tasks) is int and tasks > 0 else 0

    @staticmethod
    def effort(transcript: Path) -> str | None:
        """The effort level of the session's last turn, or None. Claude Code
        writes the effort of the turn into each assistant record."""
        return _last_turn_value(transcript, "effort", _EFFORT)

    @staticmethod
    def model(transcript: Path) -> str | None:
        """The model of the session's last turn, with its route, or None.
        Claude Code writes the model that it asked for (`requestedModel`)
        into each assistant record. The model in the message is the name
        that the backend gives, without the route."""
        return _last_turn_value(transcript, "requestedModel", _MODEL)

    def control_socket(self) -> Path | None:
        """The Claude Code 2.1.301 Unix control socket, or None off Unix.
        The path is resolved lexically, not through symlinks. TMPDIR does
        not change this path."""
        if os.name != "posix":
            return None
        base = Path("/tmp")
        if os.environ.get("TERMUX_VERSION") and os.environ.get("PREFIX"):
            base = Path(os.environ["PREFIX"]) / "tmp"
        digest = hashlib.sha256(
            os.path.abspath(unicodedata.normalize("NFC", str(self.config_dir))).encode()
        ).hexdigest()[:8]
        return base / f"cc-daemon-{os.getuid()}" / digest / "control.sock"

    def unstick_job(self, job: Job) -> bool:
        """Mark an abandoned job stopped only when no process can run it.
        A failed or uncertain check leaves the job unchanged."""

        def decline(reason: str) -> bool:
            if self._unstick_declined.get(job.short) != reason:
                logging.getLogger("hyperspace").info(
                    "%s: job %s not marked stopped: %s", job.own_id, job.short, reason
                )
                self._unstick_declined[job.short] = reason
            return False

        sid = job.session_id
        if sid is None or not _JOB_NAME.fullmatch(job.short):
            return decline("job identity is uncertain")
        control = self.control_socket()
        if control is None:
            return decline("control socket path is unknown")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            try:
                sock.connect(str(control))
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
                    return decline("control socket check is uncertain")
            else:
                return decline("a daemon answers")
        roster = self.config_dir / "daemon" / "roster.json"
        try:
            data: Any = json.loads(roster.read_text())
        except FileNotFoundError:
            data = {"workers": {}}
        except (OSError, ValueError):
            return decline("roster is unreadable")
        if not isinstance(data, dict) or not isinstance(data.get("workers"), dict):
            return decline("roster is invalid")
        worker: Any = data["workers"].get(job.short)
        if worker is not None:
            if not isinstance(worker, dict):
                return decline("roster worker is invalid")
            pid = worker.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return decline("roster pid is invalid")
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except OSError:
                return decline("roster process check is uncertain")
            else:
                return decline("roster process runs")
        if (
            self.is_running(sid)
            or self.foreign_registrations(sid)
            or any(sid in ids for ids in self.live_processes())
        ):
            return decline("session process may run")
        for registration in (self.config_dir / "sessions").glob("*.json"):
            record = _read_state(registration)
            if record is None:
                return decline("registry is unreadable")
            own = record.get("sessionId")
            matches = record.get("jobId") == job.short or (
                isinstance(own, str) and own.startswith(job.short)
            )
            if matches and (
                record.get("pidDomain") not in (None, _pid_domain()) or _alive(record)
            ):
                return decline("a job registry process may run")
        path = self.config_dir / "jobs" / job.short / "state.json"
        try:
            seen = _stamp(path)
            record = _read_state(path)
            if (
                record is None
                or record.get("sessionId") != sid
                or not isinstance(record.get("state"), str)
            ):
                return decline("job state is invalid")
            if (
                record.get("state") in ("done", "failed", "stopped")
                and record.get("tempo") != "active"
            ):
                return decline("job state is already final")
            now = (
                datetime.now(UTC)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            record.update(
                state="stopped", detail="stopped", tempo="idle", updatedAt=now
            )
            if record.get("firstTerminalAt") is None:
                record["firstTerminalAt"] = now
            for key in ("inFlight", "needs", "block"):
                record.pop(key, None)
            if not _replace(path, json.dumps(record).encode(), seen):
                return decline("job state changed during the check")
            self._unstick_declined.pop(job.short, None)
            return True
        except OSError:
            return decline("job state is unreadable")

    def set_saved_options(self, short: str, options: list[str]) -> bool:
        """Put each option of `options` in place of the same option in the
        saved options of the job `short` (see `merge_options`). A bare
        `claude --bg --resume` uses the saved options, and Claude Code
        2.1.301 also uses changed ones. Return True if the state changed.
        Leave a state whose saved options are not a list of strings."""
        if not _JOB_NAME.fullmatch(short):
            return False
        path = self.config_dir / "jobs" / short / "state.json"
        try:
            seen = _stamp(path)
        except OSError:
            return False
        record = _read_state(path)
        flags: Any = record.get("respawnFlags") if record else None
        if record is None or not isinstance(flags, list):
            return False
        old: list[Any] = flags  # pyright: ignore[reportUnknownVariableType]
        if not all(isinstance(f, str) for f in old):
            return False
        new = merge_options(cast(list[str], old), options)
        if new is old:
            return False
        record["respawnFlags"] = new
        # If Claude Code wrote the state after the read, keep its state.
        return _replace(path, json.dumps(record).encode(), seen)

    @staticmethod
    def excerpt(transcript: Path) -> str | None:
        """The text of the agent's last message: the text blocks of the
        main-chain assistant records after the last prompt, read from the end
        of the transcript."""
        try:
            with open(transcript, "rb") as f:
                start = max(0, f.seek(0, os.SEEK_END) - _EXCERPT_WINDOW)
                f.seek(start)
                data = f.read()
        except OSError:
            return None
        if start:
            data = data[data.find(b"\n") + 1 :]
        # Claude Code writes each content block of a message as a record.
        # A tool call or a tool result is between two messages.
        parts: list[str] = []
        for record in reversed(_records(data)):
            if is_prompt(record):
                break
            if record.get("type") == "user" and parts:
                break
            if not _is_assistant(record):
                continue
            if parts and tool_calls(record):
                break
            text = _text(record)
            if text:
                parts.append(text)
        if not parts:
            return None
        text = "\n\n".join(reversed(parts))
        if len(text) > MAX_STATUS_EXCERPT:
            text = text[: MAX_STATUS_EXCERPT - 1] + "…"
        return text

    @staticmethod
    def format_tail(data: bytes, turns: int) -> str:
        """The last `turns` turns of a transcript, as text: each prompt and
        each message of the agent in full, and one line for each tool call.
        `data` can start in the middle of a record."""
        records = _records(data)
        starts = [i for i, r in enumerate(records) if is_prompt(r)]
        first = starts[-turns] if 0 < turns <= len(starts) else 0
        lines: list[str] = []
        for record in records[first:]:
            if is_prompt(record):
                stamp = record.get("timestamp")
                head = f"> user ({stamp})" if isinstance(stamp, str) else "> user"
                lines += ["", head, _text(record)]
            elif _is_assistant(record):
                text = _text(record)
                if text:
                    lines += ["", text]
                lines += [
                    _tool_line(b)
                    for b in _blocks(record)
                    if b.get("type") == "tool_use"
                ]
        return "\n".join(lines).strip("\n")

    @staticmethod
    def prompts(data: bytes) -> int:
        """The number of prompts in `data`."""
        return sum(1 for r in _records(data) if is_prompt(r))

    @staticmethod
    def fork_records(data: bytes, old_id: str, new_id: str) -> bytes:
        """Copy a transcript under a new session id, the way Claude Code does
        for `--fork-session`: each record gets the new `sessionId`, and each
        record with a `uuid` also gets `forkedFrom` with the old session id
        and that uuid. Other fields do not change. Lines that are not JSON
        objects are copied as they are. NUL bytes before a record stay."""
        out: list[bytes] = []
        for line in data.splitlines(keepends=True):
            fields = _parse(line)
            if fields is None:
                out.append(line)
                continue
            prefix = line[: len(line) - len(line.lstrip(b"\x00"))]
            if "sessionId" in fields:
                fields["sessionId"] = new_id
            if isinstance(fields.get("uuid"), str):
                fields["forkedFrom"] = {
                    "sessionId": old_id,
                    "messageUuid": fields["uuid"],
                }
            newline = b"\n" if line.endswith(b"\n") else b""
            try:
                encoded = json.dumps(
                    fields, ensure_ascii=False, separators=(",", ":")
                ).encode()
            except UnicodeEncodeError:
                # JSON can contain escaped lone surrogates, but UTF-8 cannot.
                encoded = json.dumps(
                    fields, ensure_ascii=True, separators=(",", ":")
                ).encode()
            out.append(prefix + encoded + newline)
        return b"".join(out)

    @staticmethod
    def launch_marker(
        source: str | None, env: Mapping[str, str], session_id: str
    ) -> tuple[str, str | None, str | None] | None:
        """The launch id, the parent and the origin of the environment
        marker of a launch, or None if this start is not the start of the
        launched session."""
        if (
            source != "startup"
            or not env.get("HYPERSPACE_LAUNCH")
            or not env.get("CLAUDE_JOB_DIR")
            or Path(env["CLAUDE_JOB_DIR"]).name != session_id[:8]
        ):
            return None
        return (
            env["HYPERSPACE_LAUNCH"],
            env.get("HYPERSPACE_LAUNCH_PARENT"),
            env.get("HYPERSPACE_LAUNCH_ORIGIN"),
        )

    @staticmethod
    def arrival_notice(arrival: dict[str, Any]) -> str:
        """The text that the SessionStart hook prints after a teleport."""
        source: dict[str, Any] = arrival.get("source") or {}
        lines = [
            f"[hyperspace] This session was teleported (teleport {arrival['teleport_id']})."
        ]
        if source:
            lines.append(
                f"Before: host {source.get('host')}, workspace {source.get('workspace')}, "
                f"last active {source.get('last_seen')}."
            )
        lines.append(
            f"Now:    host {arrival['target_host']}, workspace {arrival['target_workspace']}."
        )
        lines.append("Earlier messages refer to paths at the old location.")
        old = arrival.get("source_tool_results")
        new = arrival.get("target_tool_results")
        if not arrival.get("tool_results", True):
            lines.append(
                "Saved tool outputs from before the teleport are not on this host."
            )
        elif old and new and old != new:
            lines.append(
                f"Saved tool outputs that earlier messages cite under {old} "
                f"are now under {new}"
            )
        lines.append(
            "Only the conversation moved. Files, uncommitted changes, and running "
            "processes did not move."
        )
        return "\n".join(lines)

    def returns_to(self, session_id: str, path: str, cwd: str) -> bool:
        """True if Claude Code puts a session that resumes in `cwd` back in
        `path`, its last directory. Claude Code 2.1.301 starts the resume in
        `cwd`, so the hooks see it first, and then moves the session back to
        its last directory if that still exists: for example a worktree below
        the lease workspace, where the launcher starts a resume, or the
        worktree of the session's own background job."""
        if os.path.isdir(path) and path.startswith(cwd.rstrip("/") + "/"):
            return True
        for job in self.jobs():
            root = (job.worktree or "").rstrip("/")
            inside = path == root or path.startswith(root + "/")
            if job.own_id == session_id and root and inside:
                return True
        return False

    @staticmethod
    def move_notice(
        old_host: str, old_workspace: str, host: str, workspace: str
    ) -> str:
        """The text for a resume in a different place, with no teleport."""
        return (
            "[hyperspace] This session was resumed in a different place. "
            f"Before: host {old_host}, workspace {old_workspace}. "
            f"Now: host {host}, workspace {workspace}. Earlier messages refer "
            "to paths at the old location."
        )

    @staticmethod
    def session_brief(session_id: str) -> str:
        """The text that the SessionStart hook prints before the notices, so
        that the agent knows the backlog model and the skills that give the
        details. See "The session brief" in the follow-ups spec. The id lets
        the agent name this session in the brief of a follow-up: in a
        background job, `CLAUDE_CODE_SESSION_ID` can hold the job's own id."""
        return (
            f"[hyperspace] Hyperspace tracks this session ({session_id}). The "
            "user reads the list of open sessions as a backlog of tasks:\n"
            "\n"
            "- One session is one unit of work. Start follow-up work as a new "
            "session. Before you start one, or when you find work that is not "
            "the task of this session, load the skill hyperspace:followups.\n"
            "- When the work of this session is complete (pushed, merged, or "
            "in a PR that does not need this session), and each follow-up has "
            "started, run `hyperspace done --note '<one-line outcome>'`. If a "
            "follow-up failed to start, do not mark the session done.\n"
            "- Before you end a turn to wait for an event, run "
            "`hyperspace status waiting --wake <kind> --note '<what you wait "
            "for>'`. The kind is `local` if the event comes from inside this "
            "process (a cron, a Monitor, a background task), else `message` "
            "(a message, a PR notification). While you wait, do not use "
            "AskUserQuestion: it holds the turn open, so wakes and messages "
            "cannot arrive. The skill hyperspace:session-status has the "
            "details."
        )
