"""The thread index of Codex, `$CODEX_HOME/state_5.sqlite` (X-5 in the
harness plugins spec). Codex keeps it in WAL mode and writes it while the
plugin reads, so the plugin reads all rows in one query and keeps them until
the files of the database change. The plugin writes only the rollout path
of a restored thread (`set_rollout`), as Codex does after a revert or an
unarchive (X-33)."""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("hyperspace")

NAME = "state_5.sqlite"
# The columns that the plugin reads. A database without them has a schema
# that the plugin does not know: it then reads no rows.
_COLUMNS = frozenset({"id", "rollout_path", "title", "name"})
# The columns that `set_rollout` writes.
_WRITE_COLUMNS = frozenset({"id", "rollout_path", "archived", "archived_at"})
# How long a write waits for a lock of Codex, in seconds.
_WRITE_TIMEOUT = 5


@dataclass(frozen=True)
class Row:
    rollout_path: str | None
    # The first prompt (`title`), and the name that the user set (`name`).
    title: str | None
    name: str | None

    @property
    def display_title(self) -> str | None:
        return self.name or self.title


class Index:
    def __init__(self, home: Path) -> None:
        self.path = home / NAME
        self._rows: dict[str, Row] = {}
        self._stamp: tuple[int, ...] | None = None

    def _change_stamp(self) -> tuple[int, ...]:
        out: list[int] = []
        for path in (self.path, Path(f"{self.path}-wal")):
            try:
                st = os.stat(path)
            except OSError:
                out += [0, 0]
                continue
            out += [st.st_mtime_ns, st.st_size]
        return tuple(out)

    def rows(self) -> dict[str, Row]:
        """The rows by thread id. Empty if the database does not exist or
        cannot be read."""
        stamp = self._change_stamp()
        if stamp == self._stamp:
            return self._rows
        self._stamp = stamp
        self._rows = self._read() if self.path.is_file() else {}
        return self._rows

    def get(self, thread: str) -> Row | None:
        return self.rows().get(thread)

    def set_rollout(self, thread: str, old: str, new: Path) -> bool:
        """Make `new` the rollout of `thread`, and the thread not archived,
        if its row still names `old`. Return True if the row changed. Raise
        `sqlite3.Error` if the write fails, and `ValueError` if the schema
        is not known."""
        db = sqlite3.connect(
            f"{self.path.as_uri()}?mode=rw", uri=True, timeout=_WRITE_TIMEOUT
        )
        try:
            columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if not _WRITE_COLUMNS <= columns:
                raise ValueError("unknown schema of the threads table")
            with db:
                found = db.execute(
                    "UPDATE threads SET rollout_path = ?, archived = 0,"
                    " archived_at = NULL WHERE id = ? AND rollout_path = ?",
                    (str(new), thread, old),
                )
            return found.rowcount == 1
        finally:
            db.close()

    def _read(self) -> dict[str, Row]:
        try:
            db = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=2)
        except sqlite3.Error as exc:
            log.info("codex: index: %s", exc)
            return {}
        try:
            columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if not _COLUMNS <= columns:
                log.info("codex: index: unknown schema of the threads table")
                return {}
            found = db.execute("SELECT id, rollout_path, title, name FROM threads")
            return {
                str(tid): Row(_text(path), _text(title), _text(name))
                for tid, path, title, name in found
            }
        except sqlite3.Error as exc:
            log.info("codex: index: %s", exc)
            return {}
        finally:
            db.close()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
