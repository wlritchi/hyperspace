"""The adapter of the `agy` flavor: the files of the Antigravity CLI.

See "The agy adapter" in the agy sessions spec. The session id is the
conversation id. The adapter backs up one log of each conversation,
`transcript_full.jsonl`, which agy writes one step at a time and extends at
its end (G-2 in the spec).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from hyperspace_client.adapters import (
    LocalFile,
    LocalSession,
    RestoreRefused,
    agy_db,
    aside_path,
    decode_segment,
    encode_segment,
)
from hyperspace_client.adapters.agy_db import RowLog
from hyperspace_protocol import MAX_STATUS_EXCERPT

if TYPE_CHECKING:
    from hyperspace_client.state import State

log = logging.getLogger("hyperspace")

HARNESS = "agy"
FLAVOR = "agy"
LOG = "transcript_full.jsonl"
# The row log of the conversation database (see "The row log" in the agy
# restore spec). The adapter writes it in the client state directory.
ROWS = "db.jsonl"
# The first segment of the session file path of a side file of `brain/<id>/`.
BRAIN = "brain"
# The side files of `brain/<id>/` that the adapter backs up as blobs (R-11).
# It skips `scratch/`, the chunks of the log, and `transcript.jsonl` (a copy
# of the log with cut fields).
_SIDE_DIRS = (
    (".system_generated", "messages"),
    (".system_generated", "subagents"),
    (".system_generated", "tasks"),
    (".user_uploaded",),
)
_STEPS = (".system_generated", "steps")
_OUTPUT = "output.txt"
# agy reads the project of a conversation from this directory next to the
# data directory (R-8). A new data directory has no such file until agy
# makes a new conversation; this is the content that agy 1.5.22 writes.
_PROJECTS = ("config", "projects")
DEFAULT_PROJECT = "default-cli-project"
_DEFAULT_PROJECT_JSON = (
    b'{\n  "id":  "default-cli-project",\n  "name":  "CLI Project",\n'
    b'  "projectResources":  {}\n}'
)
# agy sets this in the environment of the agent's shells (G-6). It is also
# the agy option of the data directory.
DATA_ENV = "ANTIGRAVITY_APP_DATA_DIR"
SESSION_ENV = "ANTIGRAVITY_CONVERSATION_ID"
# The path of the log in the directory `brain/<id>/` (G-1).
_LOG_PARTS = (".system_generated", "logs", LOG)
# agy conversation ids are UUIDs.
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_METADATA = Path("cache") / "conversation_metadata.json"
# agy's index of its conversations: the title, the workspaces, and the
# parent of a subagent's conversation. agy writes it in WAL mode, so a
# reader must see the WAL too.
_SUMMARIES = "conversation_summaries.db"
_VERSION_TIMEOUT = 10.0
# The step types whose `content` `format_tail` shows.
_PROMPT = "USER_INPUT"
_RESPONSE = "PLANNER_RESPONSE"
# agy puts the text of the user in this element of a USER_INPUT step, with
# other elements (for example the local time) after it.
_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
# The `source` of a step that the user typed (P-8 in the agy plugin spec).
_USER_SOURCE = "USER_EXPLICIT"
# The tool that shows a question to the user (P-9).
ASK_TOOL = "ask_question"
# The excerpt and the check of a turn start read only the end of the log.
_TAIL_WINDOW = 256 * 1024

# A line of /proc/locks for a held lock:
# "34: FLOCK  ADVISORY  WRITE 280489 00:26:35226332 0 EOF". A blocked request
# has "->" after the number, and is not a held lock.
_LOCK_LINE = re.compile(
    r"^\d+:\s+FLOCK\s+\S+\s+\S+\s+(\d+)\s+[0-9a-f]+:[0-9a-f]+:(\d+)\s"
)


def parse_locks(text: str) -> dict[int, set[int]]:
    """The pids that hold a `flock`, by inode. A lock does not give the
    device of the stat of its file: on btrfs, `/proc/locks` gives the device
    of the file system and `stat` the device of the subvolume. Thus only the
    inode identifies a file."""
    out: dict[int, set[int]] = {}
    for line in text.splitlines():
        found = _LOCK_LINE.match(line)
        if found is not None:
            out.setdefault(int(found.group(2)), set()).add(int(found.group(1)))
    return out


def default_state_dir() -> Path:
    value = os.environ.get("XDG_STATE_HOME")
    base = Path(value) if value else Path.home() / ".local" / "state"
    return base / "hyperspace"


def default_data_dir() -> Path:
    value = os.environ.get(DATA_ENV)
    return Path(value) if value else Path.home() / ".gemini" / "antigravity-cli"


def _children(path: Path) -> list[Path]:
    try:
        return sorted(path.iterdir())
    except OSError:
        return []


def _steps(data: bytes) -> list[dict[str, Any]]:
    """The complete step records in `data`. `data` can start or end in the
    middle of a record; such a part does not parse and is skipped."""
    out: list[dict[str, Any]] = []
    for line in data.split(b"\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)  # pyright: ignore[reportUnknownArgumentType]
    return out


def _tail_steps(path: Path) -> list[dict[str, Any]]:
    """The complete steps in the end of the log at `path`."""
    try:
        with open(path, "rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - _TAIL_WINDOW)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    if start:
        data = data[data.find(b"\n") + 1 :]
    return _steps(data)


def process_start(pid: int) -> str:
    """The start time of a process (field 22 of /proc/<pid>/stat), so that
    a reused pid is not the same process. "" if it cannot be read, for
    example off Linux."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rfind(")") + 2 :].split()[19]
    except (OSError, IndexError):
        return ""


def _uri_path(uri: object) -> str | None:
    """The absolute path of a `file://` URI, or None."""
    if not isinstance(uri, str):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    path = unquote(parsed.path)
    return path if path.startswith("/") and "\x00" not in path else None


@dataclass(frozen=True)
class Summary:
    """A row of `conversation_summaries.db`."""

    title: str
    workspaces: list[str]
    # The conversation of the agent that started this subagent, or "".
    parent: str


def _uris(value: object) -> list[str]:
    """The paths of the `file://` URIs in a JSON list, in their order."""
    try:
        found = json.loads(value) if isinstance(value, str) and value else []
    except ValueError:
        return []
    if not isinstance(found, list):
        return []
    paths = [_uri_path(uri) for uri in found]  # pyright: ignore[reportUnknownVariableType]
    return [path for path in paths if path is not None]


def _prompt_text(step: dict[str, Any]) -> str:
    content = step.get("content")
    if not isinstance(content, str):
        return ""
    found = _REQUEST.search(content)
    return found.group(1) if found else content


class Agy:
    """The files of agy in one data directory (`<data>` in the spec)."""

    harness = HARNESS
    flavor = FLAVOR

    def __init__(
        self,
        data_dir: Path | None = None,
        agy: str = "agy",
        state_dir: Path | None = None,
        locks: Path = Path("/proc/locks"),
    ) -> None:
        self.data_dir = data_dir or default_data_dir()
        self.agy = agy
        self.state_dir = state_dir or default_state_dir()
        self.locks = locks
        self._version: str | None = None
        self._version_read = False
        self._metadata: tuple[tuple[int, int], dict[str, Any]] | None = None
        self._summary_rows: tuple[tuple[int, ...], dict[str, Summary]] | None = None

    @property
    def config_dir(self) -> Path:
        """The data directory: the launcher lock and the heartbeat source."""
        return self.data_dir

    @property
    def presence_dir(self) -> Path:
        return self.data_dir / "presence"

    def log_path(self, session_id: str) -> Path:
        return self.data_dir.joinpath("brain", session_id, *_LOG_PARTS)

    def brain_dir(self, session_id: str) -> Path:
        return self.data_dir / "brain" / session_id

    def db_path(self, session_id: str) -> Path:
        return self.data_dir / "conversations" / f"{session_id}.db"

    def rows_path(self, session_id: str) -> Path:
        """The local row log: in the client state directory, for each data
        directory, never in the data directory."""
        source = hashlib.sha256(str(self.data_dir.resolve()).encode()).hexdigest()
        return self.state_dir / "agy" / source[:16] / session_id / ROWS

    def row_log(self, session_id: str) -> RowLog:
        return RowLog(self.db_path(session_id), self.rows_path(session_id))

    def change_stamp(self, session_id: str) -> tuple[int, ...]:
        """Sizes and mtimes of the log, the database and its WAL: a change
        of one of them needs a sync."""
        out: list[int] = []
        db = self.db_path(session_id)
        for path in (self.log_path(session_id), db, Path(f"{db}-wal")):
            try:
                st = path.stat()
            except OSError:
                out += [-1, -1]
                continue
            out += [st.st_size, st.st_mtime_ns]
        return tuple(out)

    # --- Liveness (G-4) ------------------------------------------------------------

    def holders(self) -> dict[int, set[str]]:
        """The conversations whose presence lock each pid holds."""
        try:
            locks = parse_locks(self.locks.read_text())
        except OSError as exc:
            log.warning("agy: %s: %s", self.locks, exc)
            return {}
        held: dict[int, set[str]] = {}
        try:
            entries = list(os.scandir(self.presence_dir))
        except OSError:
            return held
        for entry in entries:
            if not entry.name.endswith(".lock"):
                continue
            try:
                inode = entry.inode()
            except OSError:
                continue
            for pid in locks.get(inode, ()):
                held.setdefault(pid, set()).add(entry.name.removesuffix(".lock"))
        return held

    def is_running(self, session_id: str) -> bool:
        """True if a process on this host has the conversation open."""
        return any(session_id in sids for sids in self.holders().values())

    # --- Discovery -----------------------------------------------------------

    def discover(self) -> list[LocalSession]:
        """The conversations with a log and a database. The conversation of
        a subagent is a child session if agy's index gives its parent, and
        is skipped if only the cache marks it internal."""
        brain = self.data_dir / "brain"
        if not brain.is_dir():
            return []
        out: list[LocalSession] = []
        for entry in sorted(brain.iterdir()):
            if not _ID.fullmatch(entry.name) or entry.is_symlink():
                continue
            path = self.log_path(entry.name)
            # `agy conversations clean` deletes the `.db`, but keeps the log.
            if (
                path.is_file()
                and self.has_conversation(entry.name)
                and (
                    self.parent(entry.name) is not None
                    or not self.is_internal(entry.name)
                )
            ):
                out.append(LocalSession(HARNESS, entry.name, path))
        return out

    def session_for_transcript(self, path: Path) -> LocalSession | None:
        parts = path.parts
        if len(parts) < 5 or parts[-3:] != _LOG_PARTS:
            return None
        sid = parts[-4]
        if not _ID.fullmatch(sid) or parts[-5] != "brain":
            return None
        return LocalSession(HARNESS, sid, path)

    def find_transcripts(self, session_id: str) -> list[Path]:
        """The log of the conversation, if agy can resume it here: a log
        with no database (G-15) is not a resumable copy."""
        path = self.log_path(session_id)
        return [path] if path.is_file() and self.has_conversation(session_id) else []

    def transcript_index(self) -> dict[str, list[Path]]:
        out: dict[str, list[Path]] = {}
        for sid in sorted(self.conversation_ids()):
            path = self.log_path(sid)
            if path.is_file():
                out[sid] = [path]
        return out

    def local_children(self, session_id: str) -> list[str]:
        """The conversations of the subagents that this conversation
        started, from agy's index (R-12)."""
        return sorted(
            sid
            for sid, found in self._summaries().items()
            if found.parent == session_id
            and _ID.fullmatch(sid)
            and self.find_transcripts(sid)
        )

    # --- Conversation metadata (G-8) -------------------------------------------

    def _conversations(self) -> dict[str, Any]:
        path = self.data_dir / _METADATA
        try:
            st = path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if self._metadata is not None and self._metadata[0] == stamp:
                return self._metadata[1]
            body = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        found = body.get("conversations") if isinstance(body, dict) else None
        conversations: dict[str, Any] = found if isinstance(found, dict) else {}  # pyright: ignore[reportUnknownVariableType]
        self._metadata = (stamp, conversations)
        return conversations

    def _summaries(self) -> dict[str, Summary]:
        """The rows of agy's index, read again when the database or its WAL
        changes. Empty if agy has no index or its schema is not known."""
        path = self.data_dir / _SUMMARIES
        stamp: list[int] = []
        for part in (path, path.with_name(_SUMMARIES + "-wal")):
            try:
                st = part.stat()
            except OSError:
                stamp += [0, 0]
                continue
            stamp += [st.st_mtime_ns, st.st_size]
        if stamp[:2] == [0, 0]:
            return {}
        if self._summary_rows is not None and self._summary_rows[0] == tuple(stamp):
            return self._summary_rows[1]
        rows: dict[str, Summary] = {}
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
            try:
                for sid, title, uris, parent in db.execute(
                    "SELECT conversation_id, title, workspace_uris,"
                    " parent_conversation_id FROM conversation_summaries"
                ):
                    if isinstance(sid, str):
                        rows[sid] = Summary(
                            title if isinstance(title, str) else "",
                            _uris(uris),
                            parent if isinstance(parent, str) else "",
                        )
            finally:
                db.close()
        except sqlite3.Error:
            return {}
        self._summary_rows = (tuple(stamp), rows)
        return rows

    def parent(self, session_id: str) -> str | None:
        """The conversation that started this subagent's conversation."""
        found = self._summaries().get(session_id)
        if found is None or not _ID.fullmatch(found.parent):
            return None
        return found.parent

    def _entry(self, session_id: str) -> dict[str, Any]:
        entry = self._conversations().get(session_id)
        return entry if isinstance(entry, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def _summary(self, session_id: str) -> dict[str, Any]:
        summary = self._entry(session_id).get("summary")
        return summary if isinstance(summary, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def is_internal(self, session_id: str) -> bool:
        """True for a conversation of a subagent. agy 1.5.22 sets
        `is_internal` in its metadata entry, and its summary is empty."""
        entry = self._entry(session_id)
        return (
            entry.get("is_internal") is True
            or self._summary(session_id).get("Internal") is True
        )

    def workspace(self, session_id: str) -> str | None:
        """The first `file://` URI of the conversation's workspaces, from
        agy's index, else from its cache."""
        found = self._summaries().get(session_id)
        if found is not None and found.workspaces:
            return found.workspaces[0]
        uris = self._summary(session_id).get("WorkspaceURIs")
        if not isinstance(uris, list):
            return None
        for uri in uris:  # pyright: ignore[reportUnknownVariableType]
            path = _uri_path(uri)
            if path is not None:
                return path
        return None

    def no_workspace(self, path: str) -> bool:
        """True if `path` is the placeholder of a session with no workspace:
        a directory in the data directory (see `sync_workspace`)."""
        return Path(path).is_relative_to(self.data_dir)

    def sync_workspace(self, session_id: str, recorded: str | None) -> str:
        """The workspace of a session for the server: the conversation's own
        workspace, else `recorded` (where the driver started agy), else the
        session's directory in the data directory. The server needs an
        absolute path. A resume does not use that directory."""
        found = self.workspace(session_id)
        if found:
            return found
        if recorded and os.path.isabs(recorded) and not self.no_workspace(recorded):
            return recorded
        return str(self.brain_dir(session_id))

    def has_conversation(self, session_id: str) -> bool:
        """True if agy can resume the conversation on this host (G-1)."""
        return (
            bool(_ID.fullmatch(session_id))
            and (self.data_dir / "conversations" / f"{session_id}.db").is_file()
        )

    def conversation_ids(self) -> set[str]:
        """The conversations that agy can resume on this host."""
        try:
            names = os.listdir(self.data_dir / "conversations")
        except OSError:
            return set()
        return {
            n.removesuffix(".db")
            for n in names
            if n.endswith(".db") and _ID.fullmatch(n.removesuffix(".db"))
        }

    def trusts(self, workspace: str) -> bool:
        """True if `workspace` is in `trustedWorkspaces` of agy's settings.
        agy 1.5.22 compares the exact path: a directory in a trusted
        directory is not trusted. With `-i`, agy runs the first turn while
        it shows the trust prompt (G-7), so a start with a prompt must check
        first."""
        try:
            body = json.loads((self.data_dir / "settings.json").read_text())
        except (OSError, ValueError):
            return False
        trusted = body.get("trustedWorkspaces") if isinstance(body, dict) else None
        if not isinstance(trusted, list):
            return False
        want = os.path.realpath(workspace)
        return any(
            isinstance(t, str) and os.path.realpath(t) == want
            for t in trusted  # pyright: ignore[reportUnknownVariableType]
        )

    def harness_version(self) -> str | None:
        """The output of `agy --version`, read once."""
        if not self._version_read:
            self._version_read = True
            try:
                done = subprocess.run(
                    [self.agy, "--version"],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_VERSION_TIMEOUT,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            line = done.stdout.strip().splitlines()[-1:] if done.returncode == 0 else []
            self._version = line[0][:100] if line else None
        return self._version

    # --- Files and content -------------------------------------------------------

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        """The log, then the row log (so that the backup of the database is
        not older than the backup of the log), then the side files. The row
        log gets the changes of the database first."""
        sid = session.session_id
        out = [LocalFile(LOG, "log", session.transcript)]
        if self.has_conversation(sid):
            rows = self.row_log(sid)
            try:
                rows.update()
            except sqlite3.Error as exc:
                log.warning("%s: row log: %s", sid, exc)
            if rows.log.exists():
                out.append(LocalFile(ROWS, "log", rows.log))
        out += self._side_files(sid)
        return out

    def _side_files(self, session_id: str) -> list[LocalFile]:
        brain = self.brain_dir(session_id)
        out: list[LocalFile] = []
        steps = brain.joinpath(*_STEPS)
        for path in _children(steps):
            output = path / _OUTPUT
            if path.name.isdigit() and output.is_file() and not output.is_symlink():
                out.append(self._side(brain, output))
        for parts in _SIDE_DIRS:
            for path in _children(brain.joinpath(*parts)):
                if path.is_file() and not path.is_symlink():
                    out.append(self._side(brain, path))
        return out

    @staticmethod
    def _side(brain: Path, path: Path) -> LocalFile:
        rel = "/".join(encode_segment(p) for p in path.relative_to(brain).parts)
        return LocalFile(f"{BRAIN}/{rel}", "blob", path)

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        return data.rfind(b"\n") + 1

    def activity(self, rel_path: str, data: bytes) -> int:
        return len(_steps(data)) if rel_path == LOG else 0

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        if rel_path != LOG:
            return metadata
        meta = dict(metadata)
        for step in _steps(data):
            meta["record_count"] = int(meta.get("record_count", 0)) + 1
            created = step.get("created_at")
            if isinstance(created, str):
                meta.setdefault("first_timestamp", created)
                meta["last_timestamp"] = created
        return meta

    def forked_from(self, session_id: str) -> str | None:
        """The source of a fork (R-13), or None if the conversation is not a
        fork or its database cannot be read."""
        try:
            ids = agy_db.read_parent_ids(self.db_path(session_id))
        except sqlite3.Error:
            return None
        found = agy_db.forked_from(ids, session_id)
        return found if found is not None and _ID.fullmatch(found) else None

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        """The metadata that is not in the log: the title, the parent of a
        subagent's conversation, the source of a fork, and the version of
        agy."""
        out: dict[str, Any] = {}
        found = self._summaries().get(session.session_id)
        title = found.title if found is not None and found.title else None
        title = title or self._summary(session.session_id).get("Title")
        if isinstance(title, str) and title:
            out["title"] = title[:500]
        links: dict[str, str] = {}
        parent = self.parent(session.session_id)
        if parent is not None:
            links["parent"] = parent
        source = self.forked_from(session.session_id)
        if source is not None:
            links["forked_from"] = source
        if links:
            out["links"] = links
        version = self.harness_version()
        if version:
            out["harness_version"] = version
        return out

    def first_cwd(self, session: LocalSession) -> str | None:
        return self.workspace(session.session_id)

    def backup_workspace(self, session: LocalSession, recorded: str | None) -> str:
        return self.sync_workspace(session.session_id, recorded)

    def is_stub(self, session: LocalSession) -> bool:
        return False

    # --- Restore ------------------------------------------------------------------

    transcript_rel = LOG
    restores_children = True

    def restore_target(self, session_id: str, workspace: str) -> Path:
        return self.log_path(session_id)

    def restore_path(self, target: Path, rel_path: str) -> Path | None:
        sid = target.parts[-4]
        parts = [decode_segment(p) for p in rel_path.split("/")]
        if any(p in ("", ".", "..") or "/" in p or "\x00" in p for p in parts):
            return None
        if rel_path == LOG:
            return target
        if rel_path == ROWS:
            return self.rows_path(sid)
        if parts[0] != BRAIN or len(parts) < 3:
            return None
        inner = tuple(parts[1:])
        allowed = (
            inner[:2] == _STEPS and len(inner) == 4 and inner[3] == _OUTPUT
        ) or any(inner[: len(d)] == d and len(inner) == len(d) + 1 for d in _SIDE_DIRS)
        if not allowed:
            return None
        brain = self.brain_dir(sid)
        path = brain.joinpath(*inner)
        if not path.resolve().is_relative_to(brain.resolve()):
            return None
        return path

    @staticmethod
    def is_tool_result(rel_path: str) -> bool:
        return rel_path.startswith(f"{BRAIN}/{'/'.join(_STEPS)}/")

    @staticmethod
    def is_stub_data(data: bytes) -> bool:
        return False

    def prepare_restore(
        self, session_id: str, workspace: str, files: dict[str, bytes], force: bool
    ) -> AgyRestore:
        """Build the conversation database from the row log, in the target
        workspace (R-5, R-7)."""
        data = files.get(ROWS)
        if data is None:
            raise RestoreRefused(
                "the backup has no conversation database (db.jsonl): a client"
                " older than the agy restore backed it up. Sync it on its host"
                " with a newer client first"
            )
        snap = agy_db.replay(data)
        if not snap.schema.get("sql"):
            raise RestoreRefused("the backup of the conversation database is empty")
        uri = Path(workspace).as_uri()
        recorded = agy_db.workspace_uri(snap)
        if recorded not in (None, uri) and not agy_db.set_workspace(
            snap, session_id, uri
        ):
            raise RestoreRefused(
                f"cannot change the workspace of {session_id}: its database has an"
                f" unknown format. Restore it in its own workspace, {recorded}"
            )
        db = self.db_path(session_id)
        if db.exists():
            try:
                local = agy_db.read(db)
            except sqlite3.Error:
                local = None
            if local is not None and agy_db.same(local, snap):
                return AgyRestore(self, session_id, data, None, False, snap)
            if not force:
                raise RestoreRefused(
                    f"a different copy of the conversation is in {db}. Use --force"
                    " to move it aside"
                )
        db.parent.mkdir(parents=True, exist_ok=True)
        tmp = db.with_name(f".{session_id}.hyperspace-{time.time_ns()}")
        try:
            agy_db.write(snap, tmp)
        except (ValueError, sqlite3.DatabaseError) as exc:
            tmp.unlink(missing_ok=True)
            raise RestoreRefused(
                f"cannot build the conversation database from the backup: {exc}"
            ) from None
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return AgyRestore(self, session_id, data, tmp, db.exists(), snap)

    def project_file(self, snap: agy_db.Snapshot) -> Path | None:
        """The default project file, if the conversation names that project
        and the file does not exist."""
        if agy_db.project(snap) != DEFAULT_PROJECT:
            return None
        path = self.data_dir.parent.joinpath(*_PROJECTS, f"{DEFAULT_PROJECT}.json")
        return None if path.exists() else path

    @staticmethod
    def arrival_paths(target: Path) -> dict[str, str]:
        return {}

    def resume_argv(self, session_id: str) -> list[str]:
        return [self.agy, "--conversation", session_id]

    # --- Fork (R-13) ---------------------------------------------------------------

    # The row log must come from the same branch as the log.
    branch_logs: tuple[str, ...] = (ROWS,)

    @staticmethod
    def fork_log(rel_path: str, data: bytes, old_id: str, new_id: str) -> bytes:
        """The row log of the fork: a snapshot of the database that agy's
        `/fork` would make. The other logs do not contain the conversation
        id, and do not change."""
        if rel_path != ROWS:
            return data
        snap = agy_db.replay(data)
        if not snap.schema.get("sql"):
            raise RestoreRefused("the backup of the conversation database is empty")
        if not agy_db.fork(snap, old_id, new_id):
            raise RestoreRefused(
                f"cannot fork {old_id}: its database has an unknown format"
            )
        return agy_db.dump(snap)

    @staticmethod
    def fork_metadata(source: dict[str, Any]) -> dict[str, Any]:
        """The title and the agy version, which agy keeps outside the files
        of a conversation."""
        return {k: source[k] for k in ("title", "harness_version") if k in source}

    @staticmethod
    def server_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in metadata.items() if not k.startswith("_")}

    # --- Send ----------------------------------------------------------------------

    def prepare_send(self, session_id: str) -> None:
        """Read the database again, even if its size and mtime did not
        change. The row log then has each row."""
        if self.has_conversation(session_id):
            self.row_log(session_id).update(force=True)

    def move_aside(self, transcript: Path, state: State) -> list[tuple[Path, Path]]:
        """Rename the database (with its WAL), `brain/<id>/` and the
        directory of the local row log (see "Move aside" in the agy restore
        spec). The database goes first: without it, agy cannot resume the
        conversation. If a rename fails, undo the earlier renames."""
        sid = transcript.parts[-4]
        if not _ID.fullmatch(sid) or transcript != self.log_path(sid):
            raise ValueError(f"not the log of an agy conversation: {transcript}")
        cursors = [transcript, self.rows_path(sid)]
        cursors += [f.path for f in self._side_files(sid)]
        db = self.db_path(sid)
        paths = [Path(f"{db}{suffix}") for suffix in ("", "-wal", "-shm")]
        paths += [self.brain_dir(sid), self.rows_path(sid).parent]
        stamp = time.time_ns()
        moved: list[tuple[Path, Path]] = []
        try:
            for path in paths:
                if os.path.lexists(path):
                    aside = aside_path(path, stamp)
                    os.rename(path, aside)
                    moved.append((path, aside))
        except BaseException:
            for old, new in reversed(moved):
                os.replace(new, old)
            raise
        for path in cursors:
            state.forget_cursor(path)
        # The caller shows the first pair to the user. The brain directory
        # holds the log, thus it is the copy to show.
        return sorted(moved, key=lambda pair: pair[0] != self.brain_dir(sid))

    # --- Tail ----------------------------------------------------------------------

    @staticmethod
    def format_tail(data: bytes, turns: int) -> str:
        """The last `turns` turns of a log, as text: the text of each prompt
        and each response of the agent. `data` can start in the middle of a
        record."""
        steps = _steps(data)
        starts = [i for i, s in enumerate(steps) if s.get("type") == _PROMPT]
        first = starts[-turns] if 0 < turns <= len(starts) else 0
        lines: list[str] = []
        for step in steps[first:]:
            kind = step.get("type")
            if kind == _PROMPT:
                stamp = step.get("created_at")
                head = f"> user ({stamp})" if isinstance(stamp, str) else "> user"
                lines += ["", head, _prompt_text(step)]
            elif kind == _RESPONSE:
                content = step.get("content")
                if isinstance(content, str) and content:
                    lines += ["", content]
        return "\n".join(lines).strip("\n")

    @staticmethod
    def excerpt(transcript: Path) -> str | None:
        """The text of the agent's last response after the last prompt."""
        for step in reversed(_tail_steps(transcript)):
            kind = step.get("type")
            if kind == _PROMPT:
                return None
            content = step.get("content")
            if kind == _RESPONSE and isinstance(content, str) and content.strip():
                if len(content) > MAX_STATUS_EXCERPT:
                    content = content[: MAX_STATUS_EXCERPT - 1] + "…"
                return content
        return None

    @staticmethod
    def user_prompt_at(transcript: Path, index: int) -> bool:
        """True if step `index` of the log is a prompt that the user typed.
        At the first model call of a user turn, the prompt is at
        `initialNumSteps - 1`. A turn that a task, a subagent or a message
        started has no prompt there (P-8 in the agy plugin spec)."""
        if index < 0:
            return False
        for step in reversed(_tail_steps(transcript)):
            found = step.get("step_index")
            if found == index:
                return (
                    step.get("type") == _PROMPT and step.get("source") == _USER_SOURCE
                )
            if isinstance(found, int) and found < index:
                break
        return False

    @staticmethod
    def session_brief(session_id: str) -> str:
        """The brief at the start of a conversation and at the first turn
        of each agy process. See "The session brief" in the follow-ups spec;
        the tools are agy's."""
        return (
            f"[hyperspace] Hyperspace tracks this session ({session_id}). The "
            "user reads the list of open sessions as a backlog of tasks:\n"
            "\n"
            "- One session is one unit of work. Start follow-up work as a new "
            "session. Before you start one, or when you find work that is not "
            "the task of this session, read the skill hyperspace:followups.\n"
            "- When the work of this session is complete (pushed, merged, or "
            "in a PR that does not need this session), and each follow-up has "
            "started, run `hyperspace done --note '<one-line outcome>'`. If a "
            "follow-up failed to start, do not mark the session done.\n"
            "- Before you end a turn to wait for an event, run "
            "`hyperspace status waiting --wake <kind> --note '<what you wait "
            "for>'`. The kind is `local` if the event comes from inside this "
            "agy process (a background task or a subagent), else `message` "
            "(a message, a PR notification). While you wait, do not use "
            "ask_question: it holds the turn open, so wakes and messages "
            "cannot arrive. The skill hyperspace:session-status has the "
            "details.\n"
            "- Run `hyperspace` commands with `BypassSandbox: true`: the CLI "
            "needs the Hyperspace configuration, local state, and network "
            "access, which agy's terminal sandbox blocks."
        )

    @staticmethod
    def prompts(data: bytes) -> int:
        return sum(1 for s in _steps(data) if s.get("type") == _PROMPT)


@dataclass
class AgyRestore:
    """The database of a restore. `tmp` is the new database, or None if the
    local database already has the same rows. `replaces` is True if a local
    database is there; a restore with `--force` moves it aside."""

    agy: Agy
    session_id: str
    rows: bytes
    tmp: Path | None
    replaces: bool
    snap: agy_db.Snapshot
    _moved: list[tuple[Path, Path]] = field(default_factory=list[tuple[Path, Path]])
    _made: list[Path] = field(default_factory=list[Path])

    def commit(self) -> None:
        db = self.agy.db_path(self.session_id)
        if self.tmp is not None:
            if self.replaces:
                stamp = time.time_ns()
                for suffix in ("", "-wal", "-shm"):
                    old = Path(f"{db}{suffix}")
                    if old.exists():
                        aside = aside_path(old, stamp)
                        os.rename(old, aside)
                        self._moved.append((old, aside))
            os.replace(self.tmp, db)
            self.tmp = None
            self._made.append(db)
        project = self.agy.project_file(self.snap)
        if project is not None:
            project.parent.mkdir(parents=True, exist_ok=True)
            project.write_bytes(_DEFAULT_PROJECT_JSON)
            self._made.append(project)

    def rollback(self) -> None:
        if self.tmp is not None:
            self.tmp.unlink(missing_ok=True)
        for path in reversed(self._made):
            path.unlink(missing_ok=True)
        for old, aside in reversed(self._moved):
            os.replace(aside, old)

    def done(self) -> None:
        self.agy.row_log(self.session_id).adopt(self.rows)
