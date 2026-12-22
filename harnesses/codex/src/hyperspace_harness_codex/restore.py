"""The `restorer` part of the Codex plugin: restore, teleport and fork of
Codex threads. See "Restorer" in "The Codex plugin" of the harness plugins
spec.

A restore writes each rollout to `$CODEX_HOME/sessions/<date>/<name>`, and
not to the index: Codex finds a rollout by the ids in its file name (X-6,
X-29). The ids also join the rollouts of a thread after a revert, and a fork
to the rollouts of its parent (X-28), so a fork changes the ids in the file
names and in the `session_meta` of each rollout, and keeps the length of
each line.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hyperspace_client.harness_api import (
    Fork,
    LivenessUnknown,
    LocalSession,
    RestoreRefused,
    aside_path,
    decode_segment,
    holders,
)
from hyperspace_harness_codex import driver, rollout, rpc
from hyperspace_harness_codex import files as codex_files

if TYPE_CHECKING:
    from hyperspace_client.state import State

log = logging.getLogger("hyperspace")

# The namespace of the rollout ids of a fork (see `_fork_rollout`).
_FORK_NAMESPACE = uuid.UUID("5d0b6a4e-2f0c-4c55-9a51-8f7f3f1e6c21")


def _name(rel: str) -> rollout.Name | None:
    """The parts of the plain rollout that the session file path `rel`
    names, or None."""
    head, _, encoded = rel.partition("/")
    if head != codex_files.LOGS or not encoded or "/" in encoded:
        return None
    parsed = rollout.parse_name(decode_segment(encoded))
    return parsed if parsed is not None and not parsed.compressed else None


def _fork_rollout(rollout_id: str, new_id: str) -> str:
    """The rollout id in the fork `new_id` of the rollout `rollout_id` of a
    revert. A fork gets new rollout ids, because Codex finds the base of a
    rollout by its rollout id (X-28)."""
    return str(uuid.uuid5(_FORK_NAMESPACE, f"{new_id}/{rollout_id}"))


@dataclass
class CodexRestore:
    """The compressed copies of the restored rollouts (X-2). A copy whose
    bytes start the backup goes at `done`: the plain file has its bytes. A
    different copy (with --force) goes aside at `commit`."""

    remove: list[Path] = field(default_factory=list[Path])
    aside: list[Path] = field(default_factory=list[Path])
    _moved: list[tuple[Path, Path]] = field(default_factory=list[tuple[Path, Path]])

    def commit(self) -> None:
        stamp = time.time_ns()
        for path in self.aside:
            # The move of a different local copy can move it first.
            if not path.exists():
                continue
            target = aside_path(path, stamp)
            os.rename(path, target)
            self._moved.append((path, target))

    def rollback(self) -> None:
        for old, new in reversed(self._moved):
            os.replace(new, old)
        self._moved.clear()

    def done(self) -> None:
        for path in self.remove:
            path.unlink(missing_ok=True)


class CodexRestorer(codex_files.CodexFiles):
    """The adapter of Codex, with the restore, the teleport and the fork."""

    restores_children = False
    stub_reason = (
        "Codex writes such a rollout for a thread that got no message. The "
        "conversation is probably in a different thread."
    )
    branch_logs: tuple[str, ...] = ()

    def __init__(
        self,
        home: Path,
        bin: str = "codex",
        args: Sequence[str] = (),
        locks: Path = driver.LOCKS,
    ) -> None:
        super().__init__(home)
        self.bin = bin
        self.args = list(args)
        self.locks = locks

    # --- Local copies ----------------------------------------------------------

    def is_running(self, session_id: str) -> bool:
        """True while a process holds the writer lock of the thread (X-11).
        Raise `LivenessUnknown` if the locks cannot be read."""
        try:
            held = holders(self.home / driver.LOCK_DIR, locks=self.locks)
        except OSError as exc:
            raise LivenessUnknown(
                f"cannot tell if a Codex process has {session_id} loaded: {exc}"
            ) from exc
        return any(session_id in threads for threads in held.values())

    def transcript_index(self) -> dict[str, list[Path]]:
        """The main log of each thread, by its plain name: a restore writes
        the plain file next to a compressed one (X-2)."""
        return {
            tid: [_plain(self.local_main(tid, logs))]
            for tid, logs in self.scan().items()
        }

    def find_transcripts(self, session_id: str) -> list[Path]:
        logs = self.logs(session_id)
        return [_plain(self.local_main(session_id, logs))] if logs else []

    def local_children(self, session_id: str) -> list[str]:
        return []

    # --- Restore -----------------------------------------------------------------

    def main_log(self, paths: Sequence[str]) -> str | None:
        """The newest rollout in the order of Codex: with no index row, Codex
        also resumes that one (X-30)."""
        found = [(n.order, p) for p in paths if (n := _name(p)) is not None]
        return max(found)[1] if found else None

    def _local(self, thread: str, rel: str) -> Path | None:
        parsed = _name(rel)
        if parsed is None or parsed.thread != thread:
            return None
        return (
            self.home
            / codex_files.SESSIONS
            / parsed.day
            / parsed.renamed(parsed.thread, parsed.rollout)
        )

    def other_copies(
        self, session_id: str, target: Path, paths: Sequence[str]
    ) -> list[Path]:
        """The local copy of the thread, unless each of its rollouts is at
        the restore path of a rollout on the server. Such a copy can be older
        than the server, for example a copy that a lost lease kept for a
        dependent: its index row names an older rollout than the restored
        main log. The restore compares each of its rollouts with the backup,
        and `after_restore` changes the row."""
        logs = self.logs(session_id)
        if not logs:
            return []
        restored = {self.restore_path(target, rel) for rel in paths}
        if all(_plain(path) in restored for path in logs):
            return []
        return [_plain(self.local_main(session_id, logs))]

    def restore_target(self, session_id: str, workspace: str, main: str) -> Path:
        path = self._local(session_id, main)
        if path is None:
            raise RestoreRefused(f"{main} is not a rollout of {session_id}")
        return path

    def restore_path(self, target: Path, rel_path: str) -> Path | None:
        parsed = rollout.parse_name(target.name)
        return self._local(parsed.thread, rel_path) if parsed is not None else None

    @staticmethod
    def is_tool_result(rel_path: str) -> bool:
        return False

    @staticmethod
    def source_tool_results(
        config_dir: str, workspace: str, session_id: str
    ) -> str | None:
        return None

    @staticmethod
    def is_stub_data(data: bytes) -> bool:
        """See `is_stub`."""
        meta = rollout.first_meta(data)
        if meta is not None and rollout.history_base(meta) is not None:
            return False
        return not any(r.get("type") == "response_item" for r in rollout.records(data))

    def prepare_restore(
        self, session_id: str, workspace: str, files: dict[str, bytes], force: bool
    ) -> CodexRestore | None:
        """Check the compressed copies of the rollouts. Codex reads a
        compressed rollout only if the plain file does not exist (X-2)."""
        step = CodexRestore()
        for rel, data in files.items():
            path = self._local(session_id, rel)
            if path is None or path.exists():
                continue
            packed = path.with_name(path.name + rollout.ZST)
            if not packed.exists():
                continue
            try:
                local = rollout.read(packed)
            except (OSError, ValueError) as exc:
                raise RestoreRefused(f"cannot read {packed}: {exc}") from None
            if data.startswith(local):
                step.remove.append(packed)
            elif force:
                step.aside.append(packed)
            else:
                raise RestoreRefused(
                    f"local {packed} differs from the backup; use --force to "
                    "preserve it and restore"
                )
        return step if step.remove or step.aside else None

    @staticmethod
    def arrival_paths(target: Path) -> dict[str, str]:
        return {}

    def after_restore(self, session_id: str, workspace: str) -> None:
        """Make the index name the restored main log (see `_set_index`).
        Then give the thread the directory of the restore, if its rollout
        has a different one: a resume with `cwd` writes it to the rollout and
        the index, also with no turn (X-13, X-31). The thread then stays
        loaded until the daemon unloads it (X-12)."""
        logs = self.logs(session_id)
        if not logs:
            return
        self._set_index(session_id, _plain(max(logs, key=codex_files.order)))
        main = self.local_main(session_id, logs)
        cwd = self.update_metadata(
            {}, codex_files.rel_path(main.name), rollout.read(main)
        ).get("cwd")
        if cwd == workspace:
            return
        driver.start_daemon(self.bin, self.home)
        with rpc.connect(self.home) as client:
            client.thread_resume(session_id, workspace)
        log.info("%s: the directory of the thread is now %s", session_id, workspace)

    def _set_index(self, thread: str, main: Path) -> None:
        """Make the index row of `thread`, if it has one, name `main`: the
        newest rollout, which is the main log of the server, because the
        restore moved each other local copy aside. Codex resumes the rollout
        of the row, also if a newer one exists, and fails if its file is
        missing (X-33). Such a row is on a host that had the thread before a
        teleport or an archive."""
        row = self.index.get(thread)
        if row is None or row.rollout_path is None:
            return
        if os.path.abspath(row.rollout_path) == os.path.abspath(main):
            return
        try:
            changed = self.index.set_rollout(thread, row.rollout_path, main)
        except (sqlite3.Error, ValueError) as exc:
            raise OSError(f"cannot update the Codex index: {exc}") from None
        if changed:
            log.info("%s: the Codex index now names %s", thread, main)

    def resume_argv(self, session_id: str) -> list[str]:
        return [*driver.program(self.bin, self.home), "resume", *self.args, session_id]

    # --- Fork --------------------------------------------------------------------

    def fork_path(self, rel_path: str, fork: Fork) -> str:
        parsed = _name(rel_path)
        if parsed is None or parsed.thread != fork.old_id:
            raise RestoreRefused(f"{rel_path} is not a rollout of {fork.old_id}")
        new = parsed.rollout and _fork_rollout(parsed.rollout, fork.new_id)
        return codex_files.rel_path(parsed.renamed(fork.new_id, new))

    def fork_log(self, rel_path: str, data: bytes, fork: Fork) -> bytes:
        """The rollout with the ids of the fork in its `session_meta`: the
        thread id, and the rollout ids of the reverts of the source, which
        the `history_base` of a later rollout can name (X-28). The ids have
        the same length, so each byte offset of a `history_base` stays
        correct. Only the main log, which no other rollout of the thread
        points into, also gets `forked_from_id`."""
        first, newline, rest = data.partition(b"\n")
        if rollout.first_meta(first) is None:
            raise RestoreRefused(f"{rel_path} does not start with a session_meta")
        ids = {fork.old_id: fork.new_id}
        for path in fork.paths:
            parsed = _name(path)
            if parsed is not None and parsed.thread == fork.old_id and parsed.rollout:
                ids[parsed.rollout] = _fork_rollout(parsed.rollout, fork.new_id)
        for old, new in ids.items():
            if len(old) != len(new):
                raise RestoreRefused(f"cannot fork {fork.old_id}: an id has a bad form")
            first = first.replace(old.encode(), new.encode())
        if rel_path == fork.main:
            record: dict[str, Any] = json.loads(first)
            record["payload"]["forked_from_id"] = fork.old_id
            first = json.dumps(
                record, ensure_ascii=False, separators=(",", ":")
            ).encode()
        return first + newline + rest

    @staticmethod
    def fork_metadata(source: dict[str, Any]) -> dict[str, Any]:
        """The bases of the source: the fork keeps each `history_base` that
        points into a different thread."""
        return {"bases": source["bases"]} if "bases" in source else {}

    @staticmethod
    def server_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in metadata.items() if not k.startswith("_")}

    # --- Send ----------------------------------------------------------------------

    def backup_workspace(self, session: LocalSession, recorded: str | None) -> str:
        return recorded or self.first_cwd(session) or str(Path.cwd())

    def prepare_send(self, session_id: str) -> None:
        pass

    def move_aside(self, transcript: Path, state: State) -> list[tuple[Path, Path]]:
        """Rename each rollout of the thread, also a compressed copy, so
        that Codex does not find it: a name with a suffix after `.jsonl` or
        `.zst` is not a rollout for Codex (X-29). Refuse while a process has
        the thread loaded, or if `is_running` cannot tell. If a rename fails,
        undo the earlier renames."""
        parsed = rollout.parse_name(transcript.name)
        if parsed is None:
            raise ValueError(f"not a Codex rollout: {transcript}")
        thread = parsed.thread
        if self.is_running(thread):
            raise OSError(f"{thread} is loaded by a Codex process")
        paths: list[Path] = []
        for log_path in self.logs(thread):
            plain = _plain(log_path)
            for path in (plain, plain.with_name(plain.name + rollout.ZST)):
                if path.exists():
                    paths.append(path)
        main = _plain(transcript).name
        paths.sort(key=lambda p: rollout.plain_name(p.name) != main)
        stamp = time.time_ns()
        moved: list[tuple[Path, Path]] = []
        try:
            for path in paths:
                target = aside_path(path, stamp)
                os.rename(path, target)
                moved.append((path, target))
        except BaseException:
            for old, new in reversed(moved):
                os.replace(new, old)
            raise
        for path, _ in moved:
            state.forget_cursor(path)
        log.info("%s: moved %d rollouts aside", thread, len(moved))
        return moved


def _plain(path: Path) -> Path:
    return path.with_name(rollout.plain_name(path.name))
