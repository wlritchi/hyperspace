"""Keep the pages of the index in the kernel page cache.

SQLite empties the page cache of a read connection when another connection
wrote after its last transaction. The server writes many times each minute,
so each read request reads its pages through the kernel page cache. The kernel
can reclaim that cache when the node needs memory, and then each page comes
from storage again. On network storage, one page read can take 50 ms, and a
list reads hundreds of pages. A read of the index files at a regular interval
marks their pages as used, so that the kernel keeps them longer, and reads
again the pages that it reclaimed, before a request needs them.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("hyperspace")

_CHUNK = 1024 * 1024


class IndexWarmer:
    """A daemon thread that reads the index file and its WAL file every
    `interval` seconds.

    When a process closes a file descriptor of a SQLite database, the kernel
    releases every POSIX lock of that process on the file, also the locks of
    the SQLite connections. Thus the warmer opens the index file once and
    keeps it open. Call `close` only after the store is closed.
    """

    def __init__(
        self,
        index: Path,
        interval: float,
        on_pass: Callable[[float, int], None] | None = None,
        slow_seconds: float = 1.0,
    ) -> None:
        self._index = index
        self._wal = index.with_name(index.name + "-wal")
        self._interval = interval
        self._on_pass = on_pass
        self._slow_seconds = slow_seconds
        self._index_fd = os.open(index, os.O_RDONLY)
        self._wal_fd: int | None = None
        self._buffer = bytearray(_CHUNK)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="hyperspace-index-warmer", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()

    def close(self) -> None:
        """Stop the thread and close the files. Call it only after the store
        is closed (see the class)."""
        self.stop()
        os.close(self._index_fd)
        if self._wal_fd is not None:
            os.close(self._wal_fd)
            self._wal_fd = None

    def warm(self) -> tuple[float, int]:
        """Read the index file and the WAL file once. Return the time in
        seconds and the number of bytes read."""
        start = time.monotonic()
        read = self._read_all(self._index_fd)
        wal = self._wal_file()
        if wal is not None:
            read += self._read_all(wal)
        seconds = time.monotonic() - start
        if self._on_pass is not None:
            self._on_pass(seconds, read)
        if seconds > self._slow_seconds:
            log.info(
                "slow index warm pass: time=%.3fs bytes=%d (pages came from storage)",
                seconds,
                read,
            )
        return seconds, read

    def _wal_file(self) -> int | None:
        """A descriptor of the current WAL file, or None if there is none.

        SQLite can delete the WAL file and make a new one. The warmer then
        opens the new file and closes the old one. SQLite keeps no POSIX lock
        on the WAL file, and a lock is on an inode, not on a name, so this
        close cannot release a lock of the store.
        """
        try:
            current = os.stat(self._wal).st_ino
        except FileNotFoundError:
            return None
        if self._wal_fd is not None and os.fstat(self._wal_fd).st_ino != current:
            os.close(self._wal_fd)
            self._wal_fd = None
        if self._wal_fd is None:
            try:
                self._wal_fd = os.open(self._wal, os.O_RDONLY)
            except FileNotFoundError:
                return None
        return self._wal_fd

    def _read_all(self, fd: int) -> int:
        view = memoryview(self._buffer)
        offset = 0
        while not self._stop.is_set():
            n = os.preadv(fd, [view], offset)
            if n == 0:
                break
            offset += n
        return offset

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.warm()
            except OSError:
                log.exception("the index warm pass failed")
            self._stop.wait(self._interval)
