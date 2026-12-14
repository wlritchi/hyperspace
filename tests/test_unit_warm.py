# vim: filetype=python
"""The index warmer reads the index file and its current WAL file."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from metrics import Metrics
from store import Store
from warm import IndexWarmer

WAIT = 10


def test_a_pass_reads_the_index_and_the_current_wal(tmp_path: Path) -> None:
    index = tmp_path / "index.sqlite3"
    wal = tmp_path / "index.sqlite3-wal"
    index.write_bytes(b"i" * (3 * 1024 * 1024 + 5))
    passes: list[tuple[float, int]] = []
    warmer = IndexWarmer(index, 60, on_pass=lambda s, n: passes.append((s, n)))
    try:
        assert warmer.warm()[1] == index.stat().st_size
        wal.write_bytes(b"w" * 100)
        assert warmer.warm()[1] == index.stat().st_size + 100
        # SQLite made a new WAL file.
        wal.unlink()
        wal.write_bytes(b"w" * 300)
        assert warmer.warm()[1] == index.stat().st_size + 300
        wal.unlink()
        assert warmer.warm()[1] == index.stat().st_size
    finally:
        warmer.close()
    assert [n for _, n in passes] == [
        index.stat().st_size + extra for extra in (0, 100, 300, 0)
    ]


def test_the_thread_warms_a_store_and_keeps_the_index_open(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    metrics = Metrics()
    warmed = threading.Event()

    def on_pass(seconds: float, read: int) -> None:
        metrics.observe_warm(seconds, read)
        warmed.set()

    warmer = IndexWarmer(store.index_path, 3600, on_pass=on_pass)
    fd = warmer._index_fd
    warmer.start()
    try:
        assert warmed.wait(WAIT)
        warmer.stop()
        # The descriptor of the index stays open until `close`.
        assert os.fstat(fd).st_ino == store.index_path.stat().st_ino
        count = metrics.registry.get_sample_value(
            "hyperspace_index_warm_duration_seconds_count"
        )
        assert count == 1
        read = metrics.registry.get_sample_value(
            "hyperspace_index_warm_read_bytes_total"
        )
        assert read is not None and read >= store.index_path.stat().st_size
    finally:
        warmer.stop()
        store.close()
        warmer.close()
