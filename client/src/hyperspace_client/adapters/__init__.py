"""Harness adapters. Each adapter holds all knowledge of one harness's files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from hyperspace_client.state import State

FileKind = Literal["log", "blob"]
# The suffix that the client adds to the name of a local copy that it moves
# aside. The time in nanoseconds follows the suffix. Discovery skips such
# files.
SURRENDERED = ".hyperspace-surrendered-"

# Characters that a session file path segment can hold without encoding. See
# validate_file_path in hyperspace-protocol.
_SAFE = "._@+=,~-"


def encode_segment(segment: str) -> str:
    """Percent-encode a local file name for use in a session file path."""
    return quote(segment, safe=_SAFE)


def decode_segment(segment: str) -> str:
    return unquote(segment)


def aside_path(path: Path, stamp: int) -> Path:
    """The name of `path` after a move aside at `stamp`."""
    return path.with_name(f"{path.name}{SURRENDERED}{stamp}")


@dataclass(frozen=True)
class LocalSession:
    harness: str
    session_id: str
    transcript: Path


@dataclass(frozen=True)
class LocalFile:
    rel_path: str
    kind: FileKind
    path: Path


class Adapter(Protocol):
    harness: str

    def discover(self) -> list[LocalSession]:
        """The sessions on this host."""
        ...

    def session_for_transcript(self, path: Path) -> LocalSession | None: ...

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        """The local files of a session, with their session file paths."""
        ...

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        """The number of leading bytes of `data` that are safe to upload: for
        a log of records, up to the end of the last complete record."""
        ...

    def activity(self, rel_path: str, data: bytes) -> int:
        """The number of activity records in `data`."""
        ...

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        """Return `metadata` updated with the records in `data`. Keys that
        start with `_` are for the adapter and are not sent to the server."""
        ...

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        """Metadata from files that are not logs of the session, for example
        a title that the harness keeps in another file."""
        ...

    def first_cwd(self, session: LocalSession) -> str | None:
        """The working directory of the session's first record, if known."""
        ...

    def is_stub(self, session: LocalSession) -> bool:
        """True if the transcript holds no conversation, only records that
        name it. The client does not start the backup of such a session."""
        ...


class RestoreRefused(Exception):
    """A restore that must stop before it changes local files. The message
    tells the user what to do."""


class HarnessRestore(Protocol):
    """The part of a restore that only the adapter knows, for example a
    file that it makes from the restored files. The restore calls `commit`
    after it writes the files and before it takes the lease, `rollback` if
    the lease request fails, and `done` after the lease request succeeds."""

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def done(self) -> None: ...


class Restorer(Adapter, Protocol):
    """An adapter that can restore and resume a session."""

    # The session file path of the main log.
    transcript_rel: str
    # True if a restore of a session also restores its child sessions.
    restores_children: bool

    def is_running(self, session_id: str) -> bool: ...

    def find_transcripts(self, session_id: str) -> list[Path]:
        """The resumable local copies of the main log."""
        ...

    def restore_target(self, session_id: str, workspace: str) -> Path:
        """The local path of the main log after a restore into `workspace`."""
        ...

    def restore_path(self, target: Path, rel_path: str) -> Path | None:
        """The local path of a session file, for a session whose main log is
        at `target`. None for a file that the adapter does not restore. The
        path comes from the server: the adapter checks it."""
        ...

    def is_tool_result(self, rel_path: str) -> bool:
        """True for a file that `restore --no-tool-results` skips."""
        ...

    def is_stub_data(self, data: bytes) -> bool:
        """True if the main log holds no conversation (see `is_stub`)."""
        ...

    def prepare_restore(
        self, session_id: str, workspace: str, files: dict[str, bytes], force: bool
    ) -> HarnessRestore | None:
        """Prepare the adapter's part of a restore, from the downloaded
        files. Raise `RestoreRefused` to stop the restore."""
        ...

    def arrival_paths(self, target: Path) -> dict[str, str]:
        """The local paths that the arrival record holds for the notice."""
        ...

    def resume_argv(self, session_id: str) -> list[str]:
        """The command that resumes the session in its workspace."""
        ...

    # The logs that a fork takes from the same branch as the main log. A fork
    # takes all other logs from their active generation.
    branch_logs: tuple[str, ...]

    def fork_log(self, rel_path: str, data: bytes, old_id: str, new_id: str) -> bytes:
        """The content of a log of session `old_id` in its fork `new_id`.
        Raise `RestoreRefused` to stop the fork."""
        ...

    def fork_metadata(self, source: dict[str, Any]) -> dict[str, Any]:
        """The metadata that a fork takes from the server metadata of its
        source, for data that the files of the fork do not give."""
        ...

    def server_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        """The keys of `metadata` that go to the server."""
        ...

    def transcript_index(self) -> dict[str, list[Path]]:
        """The resumable local copies of the main logs, by session id."""
        ...

    def local_children(self, session_id: str) -> list[str]:
        """The child sessions of a session that have a resumable local copy.
        Empty if `restores_children` is False."""
        ...

    def backup_workspace(self, session: LocalSession, recorded: str | None) -> str:
        """Return the workspace for the sync before a surrender. `recorded`
        is the workspace in the client state."""
        ...

    def prepare_send(self, session_id: str) -> None:
        """Read the harness state again before the backup for a surrender.
        This makes the files that the adapter derives from it complete."""
        ...

    def move_aside(self, transcript: Path, state: State) -> list[tuple[Path, Path]]:
        """Rename the local copy whose main log is `transcript`, so that the
        harness cannot resume it, and forget its cursors. Return each old and
        new path; the first pair is the copy to show to the user."""
        ...
