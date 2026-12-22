"""The log of the server startup: one line for each step, with its time and
the bytes that the thread read from storage in it. On network storage with a
cold page cache, these bytes set the time of a step."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from store import Store

_PROC = Path("/proc/self")
# The counters of the calling thread only, not of the background threads.
_THREAD_IO = Path("/proc/thread-self/io")


def read_bytes() -> int | None:
    """The bytes that this thread read from storage since it started, or
    None if the system does not tell. A read from the page cache does not
    count."""
    try:
        text = _THREAD_IO.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        name, _, value = line.partition(":")
        if name == "read_bytes":
            return int(value)
    return None


def process_age() -> float | None:
    """The seconds since this process started, or None if the system does
    not tell."""
    try:
        stat = (_PROC / "stat").read_text()
        ticks = os.sysconf("SC_CLK_TCK")
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
    except (OSError, ValueError, AttributeError):
        return None
    # The command name can contain spaces: the fields start after its ")".
    fields = stat[stat.rindex(")") + 2 :].split()
    # Field 22 of the file, the start time in clock ticks after the boot.
    return max(0.0, now - int(fields[19]) / ticks)


class StartupLog:
    """Logs the startup steps. Make it in the main thread, which also did
    the imports."""

    def __init__(self, log: logging.Logger) -> None:
        self._log = log
        self._age = process_age()
        self._start = time.monotonic()
        # The reads of the Python start and of the imports.
        self._read = read_bytes()
        if self._age is not None:
            self._line("python start and imports", self._age, 0)

    @contextmanager
    def step(self, name: str) -> Generator[None]:
        start = time.monotonic()
        before = read_bytes()
        yield
        self._line(name, time.monotonic() - start, before)

    def done(self) -> None:
        """Log the total, from the start of the process if it is known."""
        total = time.monotonic() - self._start
        if self._age is None:
            self._line("all steps before listen", total, self._read)
        else:
            self._line("all steps before listen", total + self._age, 0)

    def _line(self, name: str, seconds: float, before: int | None) -> None:
        after = read_bytes()
        if before is None or after is None:
            self._log.info("startup: %s: %.3fs", name, seconds)
        else:
            self._log.info(
                "startup: %s: %.3fs, read %d bytes from storage",
                name,
                seconds,
                after - before,
            )


def start_search_sweep(store: Store, log: logging.Logger) -> threading.Thread:
    """Run `Store.sweep_search` in a daemon thread, and log its result.

    The sweep reads the generation of each passage, which on a large data
    directory is many megabytes. A search result goes through the index, so
    the text of a purged generation stays hidden until the sweep ends. Thus
    the server can listen before the sweep starts."""

    def run() -> None:
        start = time.monotonic()
        before = read_bytes()
        try:
            swept = store.sweep_search()
        except Exception:
            log.exception("the sweep of the search data failed")
            return
        after = read_bytes()
        read = (
            "" if before is None or after is None else f", read {after - before} bytes"
        )
        log.info(
            "the sweep of the search data: %.3fs%s", time.monotonic() - start, read
        )
        if swept:
            log.warning("deleted the search data of %d purged generations", swept)

    thread = threading.Thread(target=run, name="hyperspace-search-sweep", daemon=True)
    thread.start()
    return thread
