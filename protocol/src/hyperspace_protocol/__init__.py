"""Wire types, constants, and validation for the Hyperspace HTTP API.

The server and the client both import this module. It has no runtime
dependencies. Request and response bodies are JSON objects; the `TypedDict`
classes here give their shapes. Times are ISO 8601 strings in UTC with a `Z`
suffix.
"""

from __future__ import annotations

import base64
import binascii
import re
from typing import Any, Literal, NotRequired, TypedDict, cast

API_PREFIX = "/v1"

# Headers on file-data requests.
HEADER_BASE_LENGTH = "Hyperspace-Base-Length"
HEADER_SHA256 = "Hyperspace-Sha256"
HEADER_ACTIVITY = "Hyperspace-Activity"
HEADER_WORKSPACE = "Hyperspace-Workspace"
HEADER_WORKSPACE_UTF8 = "Hyperspace-Workspace-Utf8"
CAP_WORKSPACE_UTF8 = "workspace-utf8"
CAP_RESTORE_PRECONDITION = "restore-precondition"
CAP_SESSION_STATUS = "session-status"
CAP_LIVENESS = "liveness"
# `GET /sessions` takes `cursor=` and returns `next` (see `SessionList`).
CAP_LIST_CURSOR = "list-cursor"
# `GET /sessions` takes `top_level=1` and `parent=` (see "Child sessions" in
# the spec).
CAP_CHILD_SESSIONS = "child-sessions"
# `POST /wake/{harness}`, the `wake` scope, `wake_request` in the session
# state, and `wake=pending` for `GET /sessions` (see the wake spec).
CAP_WAKE = "wake"
# `POST /launch/{harness}` and the routes under it, the `launch` scope, and
# `launches` in a heartbeat (see the launch spec).
CAP_LAUNCH = "launch"
# `origin=` for `GET /sessions`, a column copy of `links.origin`, and `origin`
# in a launch (see the follow-ups spec).
CAP_SESSION_ORIGIN = "session-origin"
# `harnesses` in a heartbeat: the wake and launch verdicts count only a
# launcher that can start the harness (see the agy sessions spec).
CAP_HEARTBEAT_HARNESSES = "heartbeat-harnesses"
# Project events, the root pointer, the project fields of the session state,
# `project=` and `root` for `GET /sessions`, and `project` in a launch (see
# the projects spec).
CAP_PROJECTS = "projects"
# `GET /search`, the text routes of a session, and `text=` for `GET
# /sessions` (see the transcript search spec).
CAP_SEARCH = "search"
# `GET /sessions/{harness}/{sid}/generations/{gen}/text`: the passages of a
# range of a generation (see "Passage read" in the transcript search spec).
CAP_PASSAGES = "passages"
CAP_REQUESTS = "requests"
CAPABILITIES = [
    CAP_WORKSPACE_UTF8,
    CAP_RESTORE_PRECONDITION,
    CAP_SESSION_STATUS,
    CAP_LIVENESS,
    CAP_LIST_CURSOR,
    CAP_CHILD_SESSIONS,
    CAP_WAKE,
    CAP_LAUNCH,
    CAP_SESSION_ORIGIN,
    CAP_HEARTBEAT_HARNESSES,
    CAP_PROJECTS,
    CAP_SEARCH,
    CAP_PASSAGES,
    CAP_REQUESTS,
]

# The project that means "the root session of the account". Session ids are
# UUIDs, so this token is not the prefix of a session id.
ROOT = "root"
# The path of a session up to its shown project stops after this many steps.
MAX_PROJECT_STEPS = 64

# One request carries at most this much uncompressed file data. The client
# splits larger appends.
MAX_BODY = 8 * 1024 * 1024

MAX_SESSION_ID_LENGTH = 128
MAX_HOST_NAME_LENGTH = 64
MAX_HARNESS_LENGTH = 32
MAX_FILE_PATH_LENGTH = 512
MAX_FILE_PATH_SEGMENTS = 32
MAX_WORKSPACE_LENGTH = 4096
# Status notes are one line of characters; excerpts can have more lines.
MAX_STATUS_NOTE = 300
# The most UTF-8 bytes of the text of one passage. The plugin cuts longer
# text.
MAX_PASSAGE = 16 * 1024
MAX_EXTRACTOR_LENGTH = 64
# The most passages of one text upload.
MAX_PASSAGES = 20000
# The default and the most passages of one passage read. The text of one
# read is also at most `MAX_BODY` bytes.
DEFAULT_PASSAGE_READ = 500
MAX_PASSAGE_READ = 2000
MAX_SEARCH_QUERY = 500
MAX_SEARCH_LIMIT = 200
# The marks around the match in a snippet of a text match.
SNIPPET_START = "\x02"
SNIPPET_END = "\x03"
MAX_STATUS_EXCERPT = 1000
MAX_HEARTBEAT_SESSIONS = 1000
# A heartbeat names at most this many harnesses.
MAX_HEARTBEAT_HARNESSES = 16
# The harnesses of a heartbeat with no `harnesses` field (an older client).
DEFAULT_HARNESSES = ("claude-code",)
# Heartbeat intervals, in seconds.
MIN_HEARTBEAT_INTERVAL = 10
MAX_HEARTBEAT_INTERVAL = 3600
MAX_WAKE_HANDLE = 128
# The note of the status event that a wake with `reopen` writes starts with
# this text, and the reason follows.
REOPEN_NOTE_PREFIX = "reopened: "
# The largest `pending` of a wake that the server keeps. A larger value is
# cut to this one. SQLite cannot store integers above 2**63 - 1.
MAX_WAKE_PENDING = 2**31 - 1
# The largest prompt of a launch, in UTF-8 bytes.
MAX_LAUNCH_PROMPT = 64 * 1024
MAX_LAUNCH_NAME = 128

FileKind = Literal["log", "blob"]
# No code reads a host kind. Released clients import `HostKind`, and they
# can get this package in a newer version, so the names stay.
HostKind = Literal["workstation", "runner"]
ReadScope = Literal["own", "granted", "all"]
Scope = Literal["append", "read", "grant", "wake", "reopen", "launch"]
GenerationCause = Literal["root", "rewrite", "diverge", "fork"]
PlacementCause = Literal["start", "move", "teleport", "steal", "diverge"]
SessionState = Literal["normal", "conflicted"]
LeaseState = Literal["held", "reserved", "free"]
Status = Literal["working", "waiting", "ready", "done"]
ReadyReason = Literal["asked", "idle"]
WakeKind = Literal["local", "message"]
StatusSourceKind = Literal["user", "agent", "hook"]
ProjectSourceKind = Literal["user", "agent"]
# The rule that gave the stored project (see "The project link" in the
# projects spec).
ProjectRule = Literal["event", "continued", "origin", "default"]
LivenessState = Literal["live", "stopped", "unknown"]
WakeVerdict = Literal["live", "waking", "queued"]
LaunchState = Literal["pending", "claimed", "started", "failed", "cancelled"]
LaunchVerdict = Literal["starting", "queued"]
PassageRole = Literal["user", "agent", "tool"]
SearchMode = Literal["text", "hybrid"]
# Why a session is in the search results, in the order of the results.
SearchMatch = Literal["title", "note", "text", "semantic"]

FILE_KINDS: tuple[FileKind, ...] = ("log", "blob")
HOST_KINDS: tuple[HostKind, ...] = ("workstation", "runner")
# The most entries of `reach` that the server keeps for a host.
MAX_REACH_ENTRIES = 8
READ_SCOPES: tuple[ReadScope, ...] = ("own", "granted", "all")
STATUSES: tuple[Status, ...] = ("working", "waiting", "ready", "done")
READY_REASONS: tuple[ReadyReason, ...] = ("asked", "idle")
WAKE_KINDS: tuple[WakeKind, ...] = ("local", "message")
STATUS_SOURCE_KINDS: tuple[StatusSourceKind, ...] = ("user", "agent", "hook")
PROJECT_SOURCE_KINDS: tuple[ProjectSourceKind, ...] = ("user", "agent")
LIVENESS_STATES: tuple[LivenessState, ...] = ("live", "stopped", "unknown")
PASSAGE_ROLES: tuple[PassageRole, ...] = ("user", "agent", "tool")
SEARCH_MODES: tuple[SearchMode, ...] = ("text", "hybrid")
LAUNCH_STATES: tuple[LaunchState, ...] = (
    "pending",
    "claimed",
    "started",
    "failed",
    "cancelled",
)


class ValidationError(ValueError):
    """A name or a path that the protocol does not permit."""


_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_HOST_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_HARNESS_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Characters that a session file path segment can contain. Adapters
# percent-encode other characters.
_SEGMENT_RE = re.compile(r"[A-Za-z0-9._@+=,~%-]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def validate_session_id(value: str) -> str:
    """Return `value` if it is a valid session id, else raise."""
    if not 1 <= len(value) <= MAX_SESSION_ID_LENGTH:
        raise ValidationError("session id length must be 1 to 128")
    if not _SESSION_ID_RE.fullmatch(value):
        raise ValidationError(f"invalid session id: {value!r}")
    return value


def validate_host_name(value: str) -> str:
    """Return `value` if it is a valid host name, else raise.

    Host names are lowercase. The client lowercases the system hostname.
    """
    if not 1 <= len(value) <= MAX_HOST_NAME_LENGTH:
        raise ValidationError("host name length must be 1 to 64")
    if not _HOST_NAME_RE.fullmatch(value):
        raise ValidationError(f"invalid host name: {value!r}")
    return value


def validate_harness(value: str) -> str:
    """Return `value` if it is a valid harness name, else raise."""
    if not 1 <= len(value) <= MAX_HARNESS_LENGTH:
        raise ValidationError("harness name length must be 1 to 32")
    if not _HARNESS_RE.fullmatch(value):
        raise ValidationError(f"invalid harness name: {value!r}")
    return value


def validate_id(value: str) -> str:
    """Return `value` if it is a valid server id (generation, teleport)."""
    if not _ID_RE.fullmatch(value):
        raise ValidationError(f"invalid id: {value!r}")
    return value


def validate_file_path(value: str) -> str:
    """Return `value` if it is a valid session file path, else raise.

    A session file path is relative, uses `/` as the separator, and has no
    empty, `.`, or `..` segments. The server uses these paths only as keys,
    never as file system paths, but the client writes files from them, so
    both sides check them.
    """
    if not 1 <= len(value) <= MAX_FILE_PATH_LENGTH:
        raise ValidationError("file path length must be 1 to 512")
    segments = value.split("/")
    if len(segments) > MAX_FILE_PATH_SEGMENTS:
        raise ValidationError("file path has too many segments")
    for segment in segments:
        if segment in ("", ".", "..") or not _SEGMENT_RE.fullmatch(segment):
            raise ValidationError(f"invalid file path: {value!r}")
    return value


def validate_sha256(value: str) -> str:
    """Return `value` if it is a lowercase hex sha256 digest, else raise."""
    if not _SHA256_RE.fullmatch(value):
        raise ValidationError(f"invalid sha256: {value!r}")
    return value


def validate_workspace(value: str) -> str:
    """Return `value` if it is a valid workspace path, else raise.

    A workspace is an absolute path on its host. The server stores it as an
    opaque string.
    """
    if not 1 <= len(value) <= MAX_WORKSPACE_LENGTH:
        raise ValidationError("workspace length must be 1 to 4096")
    if not value.startswith("/") or "\x00" in value:
        raise ValidationError(f"invalid workspace: {value!r}")
    return value


def encode_workspace(value: str) -> str:
    return base64.b64encode(validate_workspace(value).encode("utf-8")).decode("ascii")


def decode_workspace(value: str) -> str:
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except (ValueError, UnicodeError, binascii.Error):
        raise ValidationError("invalid UTF-8 workspace header") from None
    return validate_workspace(decoded)


def validate_metadata(value: dict[str, Any]) -> SessionMetadata:
    """Check known fields. Unknown fields remain available for extensions."""
    for key in (
        "workspace",
        "cwd",
        "title",
        "first_timestamp",
        "last_timestamp",
        "harness_version",
        "automation",
    ):
        if key in value and not isinstance(value[key], str):
            raise ValidationError(f"metadata {key} must be a string")
    if "record_count" in value and (
        type(value["record_count"]) is not int or value["record_count"] < 0
    ):
        raise ValidationError("metadata record_count must be a nonnegative integer")
    if "links" in value and (
        not isinstance(value["links"], dict)
        or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value["links"].items()
        )
    ):
        raise ValidationError("metadata links must map strings to strings")
    return cast(SessionMetadata, value)


def _note(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    if len(value) > MAX_STATUS_NOTE:
        raise ValidationError(f"{name} is longer than {MAX_STATUS_NOTE} characters")
    if any(_is_control(c) for c in value):
        raise ValidationError(f"{name} must be one line with no control characters")
    return value


def _is_control(char: str) -> bool:
    """True for a C0 or C1 control character, or DEL."""
    code = ord(char)
    return code < 0x20 or 0x7F <= code < 0xA0


def _nonnegative_int(value: object, name: str) -> int:
    # `bool` is a subclass of `int`, but a JSON `true` is not a number.
    if type(value) is not int or value < 0:
        raise ValidationError(f"{name} must be a nonnegative integer")
    return value


def validate_status_request(value: dict[str, Any]) -> StatusRequest:
    """Check a status write, and return it with only the known fields."""
    status = value.get("status")
    if status not in STATUSES:
        raise ValidationError(f"status must be one of {list(STATUSES)}")
    request: dict[str, Any] = {"status": status}
    reason = value.get("reason")
    if status == "ready":
        if reason not in READY_REASONS:
            raise ValidationError(f"reason must be one of {list(READY_REASONS)}")
        request["reason"] = reason
    elif reason is not None:
        raise ValidationError("reason is only for the status ready")
    wake = value.get("wake")
    if status == "waiting":
        if wake not in WAKE_KINDS:
            raise ValidationError(f"wake must be one of {list(WAKE_KINDS)}")
        request["wake"] = wake
    elif wake is not None:
        raise ValidationError("wake is only for the status waiting")
    if value.get("note") is not None:
        request["note"] = _note(value["note"], "note")
    excerpt = value.get("excerpt")
    if excerpt is not None:
        if not isinstance(excerpt, str) or len(excerpt) > MAX_STATUS_EXCERPT:
            raise ValidationError(
                f"excerpt must be a string of at most {MAX_STATUS_EXCERPT} characters"
            )
        request["excerpt"] = excerpt
    source_kind = value.get("source_kind")
    if source_kind not in STATUS_SOURCE_KINDS:
        raise ValidationError(f"source_kind must be one of {list(STATUS_SOURCE_KINDS)}")
    request["source_kind"] = source_kind
    source_session = value.get("source_session")
    if source_session is not None:
        if not isinstance(source_session, str):
            raise ValidationError("source_session must be a string")
        request["source_session"] = validate_session_id(source_session)
    explicit = value.get("explicit")
    if not isinstance(explicit, bool):
        raise ValidationError("explicit must be a boolean")
    request["explicit"] = explicit
    request["base_seq"] = _nonnegative_int(value.get("base_seq"), "base_seq")
    return cast(StatusRequest, request)


def validate_project_target(value: object) -> str:
    """Return `value` if it is a project: a session id or `root`."""
    if not isinstance(value, str):
        raise ValidationError("project must be a string")
    return validate_session_id(value)


def _project_source(value: dict[str, Any], request: dict[str, Any]) -> None:
    source_kind = value.get("source_kind")
    if source_kind not in PROJECT_SOURCE_KINDS:
        raise ValidationError(
            f"source_kind must be one of {list(PROJECT_SOURCE_KINDS)}"
        )
    request["source_kind"] = source_kind
    source_session = value.get("source_session")
    if source_session is not None:
        if not isinstance(source_session, str):
            raise ValidationError("source_session must be a string")
        request["source_session"] = validate_session_id(source_session)
    request["base_seq"] = _nonnegative_int(value.get("base_seq"), "base_seq")


def validate_project_request(value: dict[str, Any]) -> ProjectRequest:
    """Check a project write, and return it with only the known fields."""
    request: dict[str, Any] = {"project": validate_project_target(value.get("project"))}
    if value.get("note") is not None:
        request["note"] = _note(value["note"], "note")
    _project_source(value, request)
    return cast(ProjectRequest, request)


def validate_root_request(value: dict[str, Any]) -> RootRequest:
    """Check a write of the root pointer."""
    session = value.get("session_id")
    if not isinstance(session, str):
        raise ValidationError("session_id must be a string")
    if session == ROOT:
        raise ValidationError("session_id must be a session id, not root")
    request: dict[str, Any] = {"session_id": validate_session_id(session)}
    _project_source(value, request)
    return cast(RootRequest, request)


def _session_ref(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError("each session must be an object")
    item = cast(dict[str, Any], value)
    harness, sid = item.get("harness"), item.get("session_id")
    if not isinstance(harness, str) or not isinstance(sid, str):
        raise ValidationError("harness and session_id must be strings")
    return {
        "harness": validate_harness(harness),
        "session_id": validate_session_id(sid),
    }


_HEARTBEAT_SOURCE = re.compile(r"[A-Za-z0-9_-]{0,64}")


def validate_heartbeat(value: dict[str, Any]) -> HeartbeatRequest:
    """Check a heartbeat, and return it with only the known fields."""
    interval = _nonnegative_int(value.get("interval"), "interval")
    if not MIN_HEARTBEAT_INTERVAL <= interval <= MAX_HEARTBEAT_INTERVAL:
        raise ValidationError(
            f"interval must be {MIN_HEARTBEAT_INTERVAL} to "
            f"{MAX_HEARTBEAT_INTERVAL} seconds"
        )
    request: dict[str, Any] = {"interval": interval}
    source = value.get("source", "")
    if not isinstance(source, str) or not _HEARTBEAT_SOURCE.fullmatch(source):
        raise ValidationError("source must be 0 to 64 letters, digits, - or _")
    if source:
        request["source"] = source
    for name in ("sessions", "unclosed"):
        items = value.get(name, [])
        if not isinstance(items, list):
            raise ValidationError(f"{name} must be a list")
        if len(cast(list[Any], items)) > MAX_HEARTBEAT_SESSIONS:
            raise ValidationError(
                f"{name} has more than {MAX_HEARTBEAT_SESSIONS} entries"
            )
        refs: list[dict[str, Any]] = []
        for item in cast(list[Any], items):
            ref = _session_ref(item)
            if name == "unclosed":
                ref["reason"] = _note(
                    cast(dict[str, Any], item).get("reason"), "reason"
                )
            refs.append(ref)
        if name == "sessions" or refs:
            request[name] = refs
    final = value.get("final", False)
    if not isinstance(final, bool):
        raise ValidationError("final must be a boolean")
    if final:
        request["final"] = True
    wakes = value.get("wakes", False)
    if not isinstance(wakes, bool):
        raise ValidationError("wakes must be a boolean")
    if wakes:
        request["wakes"] = True
    launches = value.get("launches", False)
    if not isinstance(launches, bool):
        raise ValidationError("launches must be a boolean")
    if launches:
        request["launches"] = True
    if "harnesses" in value:
        names = value["harnesses"]
        if not isinstance(names, list):
            raise ValidationError("harnesses must be a list")
        if len(cast(list[Any], names)) > MAX_HEARTBEAT_HARNESSES:
            raise ValidationError(
                f"harnesses has more than {MAX_HEARTBEAT_HARNESSES} entries"
            )
        harnesses: list[str] = []
        for name in cast(list[Any], names):
            if not isinstance(name, str):
                raise ValidationError("each harness must be a string")
            if validate_harness(name) not in harnesses:
                harnesses.append(name)
        request["harnesses"] = harnesses
    return cast(HeartbeatRequest, request)


def validate_wake_request(value: dict[str, Any]) -> WakeRequestBody:
    """Check a wake, and return it with only `session`, `pending`, `handle`
    and `reopen`. Other fields are not refused: the sender can add fields.

    `pending` and `handle` are only for information. A value that is too
    large or not clean is cut, or dropped, so that the wake is not lost. The
    same applies to the reason of `reopen`, but a reopen with no reason, or
    whose `by` is not a session id, is refused."""
    session = value.get("session")
    if not isinstance(session, str):
        raise ValidationError("session must be a string")
    pending = _nonnegative_int(value.get("pending", 0), "pending")
    request: dict[str, Any] = {
        "session": validate_session_id(session),
        "pending": min(pending, MAX_WAKE_PENDING),
    }
    handle = value.get("handle")
    if isinstance(handle, str):
        # The server writes the handle to its log.
        clean = "".join("?" if _is_control(c) else c for c in handle)
        if clean:
            request["handle"] = clean[:MAX_WAKE_HANDLE]
    reopen = value.get("reopen")
    if reopen is not None:
        request["reopen"] = _wake_reopen(reopen)
    return cast(WakeRequestBody, request)


def _wake_reopen(value: object) -> WakeReopen:
    if not isinstance(value, dict):
        raise ValidationError("reopen must be an object")
    fields = cast(dict[str, Any], value)
    reason = fields.get("reason")
    if not isinstance(reason, str):
        raise ValidationError("reopen.reason must be a string")
    # The reason becomes the note of the reopen, after REOPEN_NOTE_PREFIX.
    clean = " ".join("".join(" " if _is_control(c) else c for c in reason).split())
    if not clean:
        raise ValidationError("reopen.reason must not be empty")
    by = fields.get("by")
    if not isinstance(by, str):
        raise ValidationError("reopen.by must be a string")
    limit = MAX_STATUS_NOTE - len(REOPEN_NOTE_PREFIX)
    return {"reason": clean[:limit], "by": validate_session_id(by)}


# The model and the effort level go to Claude Code as option values. They
# cannot start with "-", so that Claude Code cannot read them as options.
_LAUNCH_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
_LAUNCH_EFFORT_RE = re.compile(r"[a-z]{1,32}")


def validate_launch_request(value: dict[str, Any]) -> LaunchRequest:
    """Check a launch, and return it with only the known fields. Other
    fields are not refused: a later client can add fields."""
    request: dict[str, Any] = {}
    rid = value.get("request")
    if rid is not None:
        if not isinstance(rid, str):
            raise ValidationError("request must be a string")
        request["request"] = validate_id(rid)
    host = value.get("host")
    if not isinstance(host, str):
        raise ValidationError("host must be a string")
    request["host"] = validate_host_name(host)
    prompt = value.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        raise ValidationError("prompt must be a string that is not empty")
    # The prompt goes to Claude Code as an argument, which cannot hold NUL.
    if "\x00" in prompt or _utf8_length(prompt, "prompt") > MAX_LAUNCH_PROMPT:
        raise ValidationError(
            f"prompt must be at most {MAX_LAUNCH_PROMPT} bytes, with no NUL"
        )
    request["prompt"] = prompt
    workspace = value.get("workspace")
    if workspace is not None:
        if not isinstance(workspace, str):
            raise ValidationError("workspace must be a string")
        _utf8_length(workspace, "workspace")
        request["workspace"] = validate_workspace(workspace)
    for name, pattern in (("model", _LAUNCH_MODEL_RE), ("effort", _LAUNCH_EFFORT_RE)):
        option = value.get(name)
        if option is None:
            continue
        if not isinstance(option, str) or not pattern.fullmatch(option):
            raise ValidationError(f"invalid {name}: {option!r}")
        request[name] = option
    name = value.get("name")
    if name is not None:
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= MAX_LAUNCH_NAME
            or name.startswith("-")
            or any(_is_control(c) for c in name)
        ):
            raise ValidationError(
                f"name must be one line of 1 to {MAX_LAUNCH_NAME} characters "
                "that does not start with -"
            )
        _utf8_length(name, "name")
        request["name"] = name
    for link in ("parent", "origin"):
        sid = value.get(link)
        if sid is not None:
            if not isinstance(sid, str):
                raise ValidationError(f"{link} must be a string")
            request[link] = validate_session_id(sid)
    project = value.get("project")
    if project is not None:
        request["project"] = validate_project_target(project)
    return cast(LaunchRequest, request)


def _utf8_length(value: str, name: str) -> int:
    # JSON can carry a lone surrogate, which has no UTF-8 form.
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValidationError(f"{name} is not valid Unicode") from None


def validate_launch_session(value: dict[str, Any]) -> str:
    """Check the body of a link, and return its session id."""
    session = value.get("session")
    if not isinstance(session, str):
        raise ValidationError("session must be a string")
    return validate_session_id(session)


def validate_launch_failure(value: dict[str, Any]) -> str:
    """Check the body of a failure, and return its reason as one line.

    The launcher sends output of Claude Code. A reason that is too long or
    not clean is cut or cleaned, so that the failure is not lost."""
    reason = value.get("reason")
    if not isinstance(reason, str):
        raise ValidationError("reason must be a string")
    clean = " ".join("".join(" " if _is_control(c) else c for c in reason).split())
    if not clean:
        raise ValidationError("reason must not be empty")
    clean = clean[:MAX_STATUS_NOTE]
    _utf8_length(clean, "reason")
    return clean


# --- Bodies -----------------------------------------------------------------


class ErrorBody(TypedDict):
    error: str
    detail: NotRequired[str]


class WhoAmI(TypedDict):
    account: str
    host: str
    scopes: list[Scope]
    read_scope: NotRequired[ReadScope]
    capabilities: NotRequired[list[str]]


class HostInfo(TypedDict):
    home: NotRequired[str]
    config_dirs: NotRequired[list[str]]
    os: NotRequired[str]
    # The path of the `hyperspace` executable, and the ways to reach the host
    # (see the remote attach spec).
    client: NotRequired[str]
    reach: NotRequired[list[dict[str, str | int]]]
    # The harnesses that `attach --new` can start on the host (see the attach
    # new harness spec). Absent: `DEFAULT_HARNESSES`.
    harnesses: NotRequired[list[str]]


class HostRecord(HostInfo):
    name: str
    registered_at: str
    updated_at: str


class Placement(TypedDict):
    host: str
    workspace: str
    cwd: NotRequired[str]
    cause: PlacementCause
    first_seen: str
    last_seen: str


class Lease(TypedDict):
    state: LeaseState
    # The holder for "held"; the target host for "reserved".
    host: NotRequired[str]
    workspace: NotRequired[str]
    since: str


class Branch(TypedDict):
    generation: str
    host: str
    activity: int
    last_append: str


class StatusSource(TypedDict):
    kind: StatusSourceKind
    # The server sets the host from the credential.
    host: str
    # An agent in a different session wrote the event.
    session_id: NotRequired[str]


class StatusEvent(TypedDict):
    seq: int
    status: Status
    # Only with "ready", and required there.
    reason: NotRequired[ReadyReason]
    # Only with "waiting", and required there.
    wake: NotRequired[WakeKind]
    note: NotRequired[str]
    source: StatusSource
    explicit: bool
    received: str


class Liveness(TypedDict):
    state: LivenessState
    # The host of a live copy, or else the host that last listed the session.
    host: str
    since: str
    # Why the host's launcher did not close the session, if it did not.
    close_blocked: NotRequired[str]


class WakeRequest(TypedDict):
    """The latest wake of a session."""

    received: str
    # The number of messages that waited, from the wake.
    count: int


class ProjectEvent(TypedDict):
    seq: int
    # A session id, or `root`.
    project: str
    source: StatusSource
    note: NotRequired[str]
    received: str


class ProjectInfo(TypedDict):
    """The stored project of a session."""

    # A session id, or `root`.
    project: str
    rule: ProjectRule
    # The seq of the latest project event, or 0. A write sends it as
    # `base_seq`.
    seq: int
    # The latest project event, if the session has one.
    event: NotRequired[ProjectEvent]
    # True for the root session. The server ignores its stored project.
    root: NotRequired[bool]


class ProjectRef(TypedDict):
    """A session on the path of projects."""

    harness: str
    session_id: str
    # Only if the caller can read the session.
    title: NotRequired[str]


RequestKind = Literal["question", "action", "notice"]
RequestState = Literal["open", "acknowledged", "resolved", "withdrawn"]
RequestOperation = Literal[
    "create", "amend", "acknowledge", "respond", "complete", "resolve", "withdraw"
]
REQUEST_KINDS: tuple[RequestKind, ...] = ("question", "action", "notice")
RESPONSE_OPERATIONS = ("acknowledge", "respond", "complete")
REQUEST_OPERATIONS = ("create", "amend", *RESPONSE_OPERATIONS, "resolve", "withdraw")


class RequestDetails(TypedDict):
    kind: RequestKind
    prompt: str
    priority: Literal["normal", "urgent"]
    context: NotRequired[str]
    choices: NotRequired[list[str]]
    blocks: NotRequired[str]


class _RequestFields(TypedDict):
    """The create event id is also the request id."""

    event_id: str
    operation: RequestOperation
    request_id: str
    base_revision: int
    choice: NotRequired[str]
    text: NotRequired[str]


class RequestChange(_RequestFields):
    """One conditional write. Only create and amend supply details."""

    details: NotRequired[RequestDetails]


class RequestEvent(_RequestFields):
    """The accepted change with the full details at this revision."""

    details: RequestDetails
    revision: int
    state: RequestState
    created: str
    received: str
    host: str
    delivery: NotRequired[Literal["pending", "delivered"]]


class RequestPage(TypedDict):
    requests: list[RequestEvent]
    next: NotRequired[int]


class RequestSummary(TypedDict):
    outstanding: int
    urgent: int
    blocked: int
    questions: int
    actions: int
    notices: int
    oldest: str
    oldest_urgent: NotRequired[str]
    oldest_blocked: NotRequired[str]


def _request_text(value: object, name: str, limit: int = 8192) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValidationError(f"{name} must have 1 to {limit} characters of text")
    if any(
        (_is_control(c) and c not in "\n\t") or 0xD800 <= ord(c) <= 0xDFFF
        for c in value
    ):
        raise ValidationError(f"invalid character in {name}")
    return value


def _request_details(value: Any) -> RequestDetails:
    if not isinstance(value, dict):
        raise ValidationError("details must be an object")
    fields = cast(dict[str, Any], value)
    if fields.keys() - {"kind", "prompt", "context", "blocks", "priority", "choices"}:
        raise ValidationError("unknown request detail")
    kind = fields.get("kind")
    if kind not in REQUEST_KINDS:
        raise ValidationError("kind must be question, action or notice")
    priority = fields.get("priority", "normal")
    if priority not in ("normal", "urgent"):
        raise ValidationError("priority must be normal or urgent")
    details: dict[str, Any] = {
        "kind": kind,
        "priority": priority,
        "prompt": _request_text(fields.get("prompt"), "prompt"),
    }
    for name in ("context", "blocks"):
        if name in fields:
            details[name] = _request_text(fields[name], name)
    if "choices" in fields:
        choices = fields["choices"]
        if (
            kind != "question"
            or not isinstance(choices, list)
            or not 1 <= len(choices) <= 32
        ):
            raise ValidationError("only a question can have 1 to 32 choices")
        labels = [_request_text(c, "choice", 256) for c in choices]
        if len(set(labels)) != len(labels):
            raise ValidationError("duplicate choice")
        details["choices"] = labels
    return cast(RequestDetails, details)


def validate_request_change(value: dict[str, Any]) -> RequestChange:
    """Reject fields that would lose part of an answer or change its meaning."""
    op = value.get("operation")
    if op not in REQUEST_OPERATIONS:
        raise ValidationError("unknown request operation")
    for name in ("event_id", "request_id"):
        if not isinstance(value.get(name), str) or not _ID_RE.fullmatch(value[name]):
            raise ValidationError(f"invalid {name}")
    base = _nonnegative_int(value.get("base_revision"), "base_revision")
    if op == "create":
        if base or value["event_id"] != value["request_id"]:
            raise ValidationError("create needs revision 0 and matching ids")
    elif not base:
        raise ValidationError("give the revision you saw")
    change: dict[str, Any] = {
        k: value[k] for k in ("operation", "event_id", "request_id", "base_revision")
    }
    if op in ("create", "amend"):
        change["details"] = _request_details(value.get("details"))
    else:
        if "text" in value:
            change["text"] = _request_text(value["text"], "text")
        if op == "respond":
            if "choice" in value:
                change["choice"] = _request_text(value["choice"], "choice", 256)
            elif "text" not in change:
                raise ValidationError("an answer needs a choice or text")
        if op == "resolve" and "text" not in change:
            raise ValidationError("describe what resolved the request")
    if value.keys() - change.keys():
        raise ValidationError("unexpected field for this operation")
    return cast(RequestChange, change)


class SessionStateBody(TypedDict):
    requests: NotRequired[RequestSummary]
    state: SessionState
    lease: Lease
    # Present for a conflicted session: the branches with activity.
    branches: NotRequired[list[Branch]]
    # Absent until the first status event. It has no excerpt.
    status: NotRequired[StatusEvent]
    # Absent until a host lists the session in a heartbeat.
    liveness: NotRequired[Liveness]
    last_append: NotRequired[str]
    # Present only while the wake request is pending.
    wake_request: NotRequired[WakeRequest]
    # The project fields: only in the session list and in the session state
    # route of a server with `projects`.
    project: NotRequired[ProjectInfo]
    # The shown project. None: the session shows at the top level.
    shown_under: NotRequired[ProjectRef | None]
    # The stored project, if the path to the shown project went past it.
    via: NotRequired[ProjectRef]
    # The number of open top-level sessions that show directly under this
    # session.
    under: NotRequired[int]
    # Only for a `done` session: where the sessions that showed under it
    # show now. None: at the top level.
    heir: NotRequired[ProjectRef | None]


class AppendResponse(TypedDict):
    generation: str
    length: int
    session: SessionStateBody


class AppendConflict(TypedDict):
    error: Literal["conflict"]
    generation: str
    length: int
    session: SessionStateBody


class CreateGenerationRequest(TypedDict):
    # Absent for the first generation of a file.
    parent: NotRequired[str]
    fork_offset: NotRequired[int]
    cause: GenerationCause


class GenerationInfo(TypedDict):
    id: str
    parent: NotRequired[str]
    fork_offset: NotRequired[int]
    cause: GenerationCause
    length: int
    activity: int
    # The host that created the generation.
    host: str
    created: str
    last_append: str
    # The host of the last append, in a manifest. After a teleport, a
    # generation can continue on a host other than `host`. An older server
    # does not send it.
    last_host: NotRequired[str]


class BlobVersion(TypedDict):
    version: int
    sha256: str
    size: int
    host: str
    created: str


class LogManifest(TypedDict):
    path: str
    kind: Literal["log"]
    generations: list[GenerationInfo]
    # The leaf of the active branch.
    active: str
    versions: NotRequired[list[BlobVersion]]


class BlobManifest(TypedDict):
    path: str
    kind: Literal["blob"]
    versions: list[BlobVersion]


class SessionMetadata(TypedDict, total=False):
    workspace: str
    cwd: str
    title: str
    first_timestamp: str
    last_timestamp: str
    harness_version: str
    record_count: int
    # Links to other sessions, for example {"forked_from": "<sid>"}. A child
    # session has {"parent": "<sid>"}. A session that another session started
    # as a task of its own has {"origin": "<sid>"}.
    links: dict[str, str]
    # The tool that started the session for the work of another session,
    # for example "security-review". Such a session is not top-level, also
    # with no parent link.
    automation: str


class TeleportEvent(TypedDict):
    id: str
    source: NotRequired[Placement]
    target_host: str
    target_workspace: str
    steal: bool
    created: str


class ForkEvent(TypedDict):
    session_id: str
    source_generation: str
    source_offset: int
    created: str


class Manifest(TypedDict):
    harness: str
    session_id: str
    metadata: SessionMetadata
    state: SessionStateBody
    placements: list[Placement]
    teleports: list[TeleportEvent]
    files: list[LogManifest | BlobManifest]
    forked_from: NotRequired[ForkEvent]
    # Opaque snapshot token for conditional restore finalization.
    revision: NotRequired[str]


class SessionSummary(TypedDict):
    harness: str
    session_id: str
    metadata: SessionMetadata
    state: SessionStateBody
    last_placement: NotRequired[Placement]
    # The excerpt of the latest status event.
    excerpt: NotRequired[str]


class SessionList(TypedDict):
    sessions: list[SessionSummary]
    # An opaque cursor for the next page: send it back as `cursor=`, with the
    # same filters. Absent at the end of the list. Servers without the
    # `list-cursor` capability never send it.
    next: NotRequired[str]
    # Only on the first page of a list with `open=1`, from a server with
    # `projects`: the root session, with no filter, also if it is `done`.
    root: NotRequired[SessionSummary]


class SurrenderRequest(TypedDict):
    reserved_for: NotRequired[str]


class TeleportRequest(TypedDict):
    workspace: str
    steal: NotRequired[bool]
    expected_revision: NotRequired[str]
    teleport_id: NotRequired[str]


class TeleportResponse(TypedDict):
    teleport: TeleportEvent
    session: SessionStateBody


class ForkRequest(TypedDict):
    generation: str
    offset: int


class ForkResponse(TypedDict):
    session_id: str


class GrantRequest(TypedDict):
    host: str


class StatusRequest(TypedDict):
    status: Status
    reason: NotRequired[ReadyReason]
    wake: NotRequired[WakeKind]
    note: NotRequired[str]
    excerpt: NotRequired[str]
    source_kind: StatusSourceKind
    source_session: NotRequired[str]
    explicit: bool
    # The seq of the latest event that the writer saw, or 0 if it saw none.
    base_seq: int


class StatusResponse(TypedDict):
    status: StatusEvent


class ProjectRequest(TypedDict):
    """The body of `POST /sessions/{harness}/{sid}/project`."""

    # A session id, or `root`.
    project: str
    note: NotRequired[str]
    source_kind: ProjectSourceKind
    source_session: NotRequired[str]
    # The seq of the latest project event that the writer saw, or 0.
    base_seq: int


class ProjectResponse(TypedDict):
    project: ProjectEvent


class StaleProject(TypedDict):
    """The body of `409 stale_project`."""

    error: Literal["stale_project"]
    detail: str
    # The current event, if the session has one.
    project: NotRequired[ProjectEvent]


class RootEvent(TypedDict):
    seq: int
    # None after a purge of the session that the event named.
    session_id: str | None
    source: StatusSource
    received: str


class RootRequest(TypedDict):
    """The body of `PUT /root`."""

    session_id: str
    source_kind: ProjectSourceKind
    source_session: NotRequired[str]
    # The seq of the latest root event that the writer saw, or 0.
    base_seq: int


class RootBody(TypedDict):
    """The body of `GET /root`, of `PUT /root`, and of `409 stale_root`
    (with `error` and `detail`)."""

    # The root session, after the `continued-in` steps. None: no root
    # session.
    root: ProjectRef | None
    # The seq of the latest root event, or 0.
    seq: int
    event: NotRequired[RootEvent]


class StaleStatus(TypedDict):
    """The body of `409 stale_status`."""

    error: Literal["stale_status"]
    detail: str
    # The current event, if the session has one.
    status: NotRequired[StatusEvent]


class HeartbeatSession(TypedDict):
    harness: str
    session_id: str


class UnclosedSession(TypedDict):
    harness: str
    session_id: str
    reason: str


class HeartbeatRequest(TypedDict):
    interval: int
    # The client's id for the harness config directory. A host with more than
    # one config directory sends one heartbeat for each; each replaces only
    # the earlier heartbeat with the same source. Absent: "".
    source: NotRequired[str]
    sessions: list[HeartbeatSession]
    unclosed: NotRequired[list[UnclosedSession]]
    # The launcher stops after this heartbeat.
    final: NotRequired[bool]
    # A launcher that acts on wakes sends this. A heartbeat without it (for
    # example from a hook) keeps the wake mark of the source.
    wakes: NotRequired[bool]
    # A launcher that acts on launches sends this, together with `wakes`. A
    # heartbeat with `wakes` and without `launches` clears the launch mark of
    # the source; a heartbeat without both keeps it.
    launches: NotRequired[bool]
    # The harnesses that the launcher of this source can start. The server
    # keeps the value of the last heartbeat that sets the wake or launch
    # marks. Absent: `DEFAULT_HARNESSES`.
    harnesses: NotRequired[list[str]]


class HeartbeatResponse(TypedDict):
    received: str
    # The listed sessions that the server recorded.
    recorded: int


class WakeRequestBody(TypedDict):
    """The body of `POST /wake/{harness}`. The server ignores `event`,
    `account` and `items`: the credential gives the account."""

    event: NotRequired[str]
    account: NotRequired[str]
    session: str
    # A name of the session for logs.
    handle: NotRequired[str]
    # The number of messages that wait. Absent: 0.
    pending: NotRequired[int]
    items: NotRequired[list[Any]]
    # Reopen the session if it is `done`. Needs the `reopen` scope.
    reopen: NotRequired[WakeReopen]


class WakeReopen(TypedDict):
    # One line: why the sender reopens the session.
    reason: str
    # The session that sent the message.
    by: str


class WakeResponse(TypedDict):
    verdict: WakeVerdict


class LaunchRequest(TypedDict):
    """The body of `POST /launch/{harness}`."""

    # A random id from the caller. The server keeps it for 24 hours, so that
    # the caller can send the same request again.
    request: NotRequired[str]
    host: str
    prompt: str
    # An absolute path on the host. Absent: the launcher's default.
    workspace: NotRequired[str]
    model: NotRequired[str]
    effort: NotRequired[str]
    name: NotRequired[str]
    # A session of the account. The new session gets it as `links.parent`.
    parent: NotRequired[str]
    # A session of the account. The new session gets it as `links.origin`.
    origin: NotRequired[str]
    # A session of the account, or `root`. The server writes it as the first
    # project event of the new session. A server without `projects`
    # ignores it.
    project: NotRequired[str]


class LaunchResponse(TypedDict):
    launch: str
    verdict: LaunchVerdict


class Launch(TypedDict):
    """A launch, as `GET /launch/{harness}/{launch}` and the launcher's
    routes give it."""

    launch: str
    harness: str
    host: str
    state: LaunchState
    # The host of the credential that sent the launch.
    caller: str
    created: str
    # The time of the last change of the state.
    updated: str
    workspace: NotRequired[str]
    model: NotRequired[str]
    effort: NotRequired[str]
    name: NotRequired[str]
    parent: NotRequired[str]
    origin: NotRequired[str]
    project: NotRequired[str]
    # Only in the launcher's routes, and only while the launch is `pending`
    # or `claimed`.
    prompt: NotRequired[str]
    # Only when `started`.
    session: NotRequired[str]
    # Only when `failed`.
    reason: NotRequired[str]


class LaunchList(TypedDict):
    """The body of `GET /launch/{harness}?state=pending`, oldest first."""

    launches: list[Launch]


class Passage(TypedDict):
    """A part of the text of a log, for search (see the transcript search
    spec). `start` and `end` are the byte range of its record in the
    generation."""

    start: int
    end: int
    role: PassageRole
    text: str


class TextUpload(TypedDict):
    """The body of `PUT /sessions/{harness}/{sid}/generations/{gen}/text`:
    the passages of the bytes `[start, end)` of the generation."""

    extractor: str
    start: int
    end: int
    passages: list[Passage]


class TextCoverage(TypedDict):
    """How far the passages of a generation go, and the extractor that made
    them."""

    extractor: str
    end: int


class GenerationText(TypedDict):
    """The coverage of one generation of a log. `extractor` is empty and
    `end` is `fork_offset` if the generation has no coverage."""

    # The session file path of the log.
    path: str
    length: int
    fork_offset: int
    extractor: str
    end: int


class TextCoverageList(TypedDict):
    """The body of `GET /sessions/{harness}/{sid}/text`: each generation of
    the logs of the session."""

    generations: dict[str, GenerationText]


class CoveredPart(TypedDict):
    """A part of a passage read whose passages are all in the answer."""

    start: int
    end: int
    extractor: str


class PassageRange(TypedDict):
    """The body of `GET /sessions/{harness}/{sid}/generations/{gen}/text`.
    `start` is more than the requested start if the limit cut the answer."""

    generation: str
    length: int
    fork_offset: int
    start: int
    end: int
    covered: list[CoveredPart]
    passages: list[Passage]


class Snippet(TypedDict):
    role: PassageRole
    # A text match has the match between `SNIPPET_START` and `SNIPPET_END`.
    text: str


class SearchResult(TypedDict):
    session: SessionSummary
    match: SearchMatch
    snippets: list[Snippet]


class SearchResponse(TypedDict):
    """The body of `GET /search`, the best results first."""

    results: list[SearchResult]
    # True if vectors ranked the results.
    semantic: bool


def validate_text_upload(value: dict[str, Any]) -> TextUpload:
    """Check a text upload, and return it with only the known fields."""
    extractor = value.get("extractor")
    if (
        not isinstance(extractor, str)
        or not 1 <= len(extractor) <= MAX_EXTRACTOR_LENGTH
        or any(_is_control(c) for c in extractor)
    ):
        raise ValidationError(
            f"extractor must be a string of 1 to {MAX_EXTRACTOR_LENGTH} characters"
        )
    start = _nonnegative_int(value.get("start"), "start")
    end = _nonnegative_int(value.get("end"), "end")
    if end < start:
        raise ValidationError("end must not be less than start")
    raw = value.get("passages")
    if not isinstance(raw, list):
        raise ValidationError("passages must be a list")
    items = cast(list[Any], raw)
    if len(items) > MAX_PASSAGES:
        raise ValidationError(f"at most {MAX_PASSAGES} passages")
    passages: list[Passage] = []
    last = start
    for item in items:
        if not isinstance(item, dict):
            raise ValidationError("each passage must be an object")
        fields = cast(dict[str, Any], item)
        p_start = _nonnegative_int(fields.get("start"), "passage start")
        p_end = _nonnegative_int(fields.get("end"), "passage end")
        if not last <= p_start < p_end <= end:
            raise ValidationError(
                "passages must be in [start, end), in the order of start"
            )
        last = p_start
        role = fields.get("role")
        if role not in PASSAGE_ROLES:
            raise ValidationError(f"role must be one of {list(PASSAGE_ROLES)}")
        text = fields.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValidationError("passage text must be a string that is not empty")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            raise ValidationError("passage text must be valid Unicode") from None
        if size > MAX_PASSAGE:
            raise ValidationError(f"passage text is longer than {MAX_PASSAGE} bytes")
        passages.append({"start": p_start, "end": p_end, "role": role, "text": text})
    return {"extractor": extractor, "start": start, "end": end, "passages": passages}
