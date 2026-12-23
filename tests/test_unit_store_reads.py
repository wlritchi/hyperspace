# vim: filetype=python
"""Reads on the read connections: they do not stop writes, they see only
committed data, and they cannot write."""

import hashlib
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import Settings
from store import NotFound, SessionKey, Store, Writer, track_waits

KEY = SessionKey("acct", "claude-code", "s1")
LAPTOP = Writer("acct", "laptop", "/home/wlritchi/hyperspace")
# The maximum time in seconds for a step that must not block.
WAIT = 10
# The maximum time that a thread holds a transaction open. It is longer than
# WAIT, so that a step that blocks fails before the hold ends.
HOLD = 3 * WAIT


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data")
    s.add_metadata(KEY, LAPTOP, {"title": "first"})
    yield s
    s.close()


def events(store: Store) -> int:
    return store._db.execute("SELECT COUNT(*) FROM metadata_events").fetchone()[0]


def title(store: Store) -> str:
    return store.list_sessions("acct", "laptop", "all")[0]["metadata"]["title"]


def test_a_slow_read_does_not_stop_a_write(store: Store) -> None:
    reading, release = threading.Event(), threading.Event()
    seen: list[int] = []

    def slow_read() -> None:
        seen.append(events(store))
        reading.set()
        release.wait(HOLD)
        seen.append(events(store))

    with ThreadPoolExecutor(2) as pool:
        reader = pool.submit(store.snapshot, slow_read)
        try:
            assert reading.wait(WAIT)
            write = pool.submit(store.add_metadata, KEY, LAPTOP, {"title": "second"})
            write.result(WAIT)
        finally:
            release.set()
        reader.result(WAIT)
    # The read kept its snapshot, and the next read sees the write.
    assert seen == [1, 1]
    assert store.snapshot(lambda: events(store)) == 2
    assert title(store) == "second"


def test_a_read_sees_only_committed_writes_and_does_not_wait(store: Store) -> None:
    written, commit = threading.Event(), threading.Event()

    def slow_write() -> None:
        with store._tx():
            store.add_metadata(KEY, LAPTOP, {"title": "second"})
            written.set()
            commit.wait(HOLD)

    with ThreadPoolExecutor(3) as pool:
        writer = pool.submit(slow_write)
        try:
            assert written.wait(WAIT)
            # The writer holds the store lock and the database write lock.
            count = pool.submit(store.snapshot, lambda: events(store))
            assert count.result(WAIT) == 1
            assert pool.submit(title, store).result(WAIT) == "first"
        finally:
            commit.set()
        writer.result(WAIT)
    assert store.snapshot(lambda: events(store)) == 2
    assert title(store) == "second"


def test_a_read_transaction_cannot_write(store: Store) -> None:
    with pytest.raises(RuntimeError, match="inside a read transaction"):
        store.snapshot(lambda: store.add_metadata(KEY, LAPTOP, {"title": "x"}))
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        store.snapshot(lambda: store._db.execute("DELETE FROM metadata_events"))
    assert store.snapshot(lambda: events(store)) == 1


def test_a_read_in_a_write_transaction_sees_its_writes(store: Store) -> None:
    with store._tx():
        store.add_metadata(KEY, LAPTOP, {"title": "second"})
        assert store.manifest(KEY)["metadata"].get("title") == "second"
        assert title(store) == "second"


def test_a_read_waits_for_a_free_read_connection(tmp_path: Path) -> None:
    store = Store(tmp_path / "data", read_connections=1)
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        holding.set()
        release.wait(HOLD)

    try:
        with ThreadPoolExecutor(1) as pool:
            held = pool.submit(store.snapshot, hold)
            assert holding.wait(WAIT)
            timer = threading.Timer(0.3, release.set)
            timer.start()
            with track_waits() as waits:
                assert store.list_hosts("acct") == []
            timer.join()
            held.result(WAIT)
        assert waits.reader >= 0.2
        assert waits.writer == 0
    finally:
        release.set()
        store.close()


def test_a_write_counts_its_wait_for_the_writer(store: Store) -> None:
    holding = threading.Event()

    def hold() -> None:
        with store._tx():
            holding.set()
            time.sleep(0.3)

    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(hold)
        assert holding.wait(WAIT)
        with track_waits() as waits:
            store.add_metadata(KEY, LAPTOP, {"title": "second"})
        held.result(WAIT)
    assert waits.writer >= 0.2
    assert waits.reader == 0


def test_page_cache_sizes(tmp_path: Path) -> None:
    store = Store(tmp_path / "data", read_cache_bytes=4 * 1024**2)
    try:
        writer = store._writer.execute("PRAGMA cache_size").fetchone()[0]
        reader = store.snapshot(
            lambda: store._db.execute("PRAGMA cache_size").fetchone()[0]
        )
        # Negative sizes are in KiB.
        assert (writer, reader) == (-128 * 1024, -4 * 1024)
    finally:
        store.close()


def test_read_settings_from_the_environment() -> None:
    settings = Settings.from_env(
        {
            "HYPERSPACE_DATA_DIR": "/data",
            "HYPERSPACE_READ_CONNECTIONS": "3",
            "HYPERSPACE_READ_CACHE_BYTES": "1048576",
            "HYPERSPACE_SLOW_REQUEST_SECONDS": "2.5",
        }
    )
    assert settings.read_connections == 3
    assert settings.read_cache_bytes == 1024**2
    assert settings.slow_request_seconds == 2.5
    defaults = Settings.from_env({"HYPERSPACE_DATA_DIR": "/data"})
    assert defaults.read_connections == 8
    assert defaults.read_cache_bytes == 16 * 1024**2
    assert defaults.slow_request_seconds == 1.0


def test_audited_reads_do_not_wait_for_the_writer(tmp_path: Path) -> None:
    clock_time = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    store = Store(
        tmp_path / "data",
        clock=lambda: clock_time,
        audit_flush_seconds=60.0,
    )
    gen = store.create_generation(KEY, "transcript.jsonl", LAPTOP, "root")["id"]
    payload = b"hello world\n"
    store.append(KEY, gen, LAPTOP, 0, payload, hashlib.sha256(payload).hexdigest(), 1)
    blob = b"tool output"
    store.put_blob(
        KEY, "tool-results/out.txt", LAPTOP, blob, hashlib.sha256(blob).hexdigest()
    )
    holding, release = threading.Event(), threading.Event()

    def hold_writer() -> None:
        with store._tx():
            holding.set()
            release.wait(HOLD)

    try:
        with ThreadPoolExecutor(2) as pool:
            holder = pool.submit(hold_writer)
            try:
                assert holding.wait(WAIT)
                with track_waits() as waits:
                    manifest = pool.submit(
                        store.read_authorized,
                        KEY,
                        "laptop",
                        "all",
                        lambda: store.manifest(KEY),
                        "manifest",
                    ).result(WAIT)
                    data = pool.submit(
                        store.read_authorized,
                        KEY,
                        "laptop",
                        "all",
                        lambda: store.read_log(KEY, gen, 0, len(payload)),
                        f"log:{gen}",
                    ).result(WAIT)
                    got_blob = pool.submit(
                        store.read_authorized,
                        KEY,
                        "laptop",
                        "all",
                        lambda: store.read_blob(KEY, "tool-results/out.txt", None),
                        "blob:tool-results/out.txt",
                    ).result(WAIT)
                    passages = pool.submit(
                        store.read_authorized,
                        KEY,
                        "laptop",
                        "all",
                        lambda: store.read_passages(KEY, gen, 0, len(payload), 10),
                        f"text:{gen}",
                    ).result(WAIT)
                    pool.submit(store.audit_reads, [KEY], "laptop", "search").result(
                        WAIT
                    )
                assert manifest["session_id"] == KEY.session_id
                assert data == payload
                assert got_blob == blob
                assert passages["generation"] == gen
                assert waits.writer == 0
            finally:
                release.set()
            holder.result(WAIT)
        # Advance the clock before flushing: the rows keep the read time.
        clock_time += timedelta(minutes=5)
        store.flush_audit()
        rows = store._db.execute(
            "SELECT ts, host, harness, session_id, what FROM read_audit ORDER BY id"
        ).fetchall()
        expected_ts = "2026-12-23T12:00:00.000000Z"
        assert [tuple(r) for r in rows] == [
            (expected_ts, "laptop", "claude-code", "s1", "manifest"),
            (expected_ts, "laptop", "claude-code", "s1", f"log:{gen}"),
            (expected_ts, "laptop", "claude-code", "s1", "blob:tool-results/out.txt"),
            (expected_ts, "laptop", "claude-code", "s1", f"text:{gen}"),
            (expected_ts, "laptop", "claude-code", "s1", "search"),
        ]
    finally:
        release.set()
        store.close()


def test_audit_queue_flushes_on_timer_and_batches_at_limit(tmp_path: Path) -> None:
    holds: list[float] = []
    store = Store(
        tmp_path / "data",
        audit_flush_seconds=0.05,
        audit_batch_size=3,
        on_writer_hold=holds.append,
    )
    try:
        store.add_metadata(KEY, LAPTOP, {"title": "first"})
        holds.clear()
        for i in range(3):
            store.read_authorized(
                KEY, "laptop", "all", lambda: store.manifest(KEY), f"m:{i}"
            )
        # Reached batch_size: flushes promptly in one transaction.
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            count = store.snapshot(
                lambda: store._db.execute("SELECT COUNT(*) FROM read_audit").fetchone()[
                    0
                ]
            )
            if count == 3:
                break
            time.sleep(0.01)
        assert count == 3
        assert len(holds) == 1
        # A single read flushes after the timer expires.
        store.read_authorized(
            KEY, "laptop", "all", lambda: store.manifest(KEY), "timer"
        )
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            count = store.snapshot(
                lambda: store._db.execute("SELECT COUNT(*) FROM read_audit").fetchone()[
                    0
                ]
            )
            if count == 4:
                break
            time.sleep(0.01)
        assert count == 4
    finally:
        store.close()


def test_audit_queue_backpressures_without_dropping_rows(tmp_path: Path) -> None:
    store = Store(
        tmp_path / "data",
        audit_flush_seconds=0.02,
        audit_batch_size=2,
        audit_max_queued=2,
    )
    store.add_metadata(KEY, LAPTOP, {"title": "first"})
    holding, release = threading.Event(), threading.Event()
    third_done = threading.Event()

    def hold_writer() -> None:
        with store._tx():
            holding.set()
            release.wait(HOLD)

    def third_read() -> None:
        store.read_authorized(KEY, "laptop", "all", lambda: store.manifest(KEY), "r3")
        third_done.set()

    try:
        with ThreadPoolExecutor(2) as pool:
            holder = pool.submit(hold_writer)
            try:
                assert holding.wait(WAIT)
                store.read_authorized(
                    KEY, "laptop", "all", lambda: store.manifest(KEY), "r1"
                )
                store.read_authorized(
                    KEY, "laptop", "all", lambda: store.manifest(KEY), "r2"
                )
                blocked = pool.submit(third_read)
                # The queue is full and the writer is held, so the 3rd read waits.
                assert not third_done.wait(0.2)
            finally:
                release.set()
            holder.result(WAIT)
            blocked.result(WAIT)
        store.flush_audit()
        whats = [
            r["what"]
            for r in store._db.execute(
                "SELECT what FROM read_audit ORDER BY id"
            ).fetchall()
        ]
        assert whats == ["r1", "r2", "r3"]
    finally:
        release.set()
        store.close()


def test_audit_queue_flushes_on_checkpoint_and_close_and_survives_purge(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    store = Store(data, audit_flush_seconds=60.0)
    store.add_metadata(KEY, LAPTOP, {"title": "secret"})
    store.read_authorized(KEY, "laptop", "all", lambda: store.manifest(KEY), "before")
    # Purge and reuse the rowid before the queued audit commits.
    store.purge_session(KEY, "leaked")
    other = SessionKey("acct", "claude-code", "s2")
    store.add_metadata(other, LAPTOP, {"title": "fresh"})
    store.checkpoint()
    rows = store._db.execute(
        "SELECT account, harness, session_id, what FROM read_audit ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("acct", "claude-code", "s1", "before")]
    # A read queued before close() is committed before the database closes.
    store.read_authorized(other, "laptop", "all", lambda: store.manifest(other), "end")
    store.close()
    reopened = Store(data)
    try:
        rows = reopened._db.execute(
            "SELECT session_id, what FROM read_audit ORDER BY id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("s1", "before"), ("s2", "end")]
    finally:
        reopened.close()


def test_audit_queue_retries_after_transient_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "data", audit_flush_seconds=60.0)
    try:
        store.add_metadata(KEY, LAPTOP, {"title": "first"})
        store.read_authorized(KEY, "laptop", "all", lambda: store.manifest(KEY), "r1")
        store.read_authorized(KEY, "laptop", "all", lambda: store.manifest(KEY), "r2")
        real_write = store._write_audit_batch
        failed_once = False

        def flaky_write(entries: Any) -> None:
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise sqlite3.OperationalError("database is locked")
            real_write(entries)

        monkeypatch.setattr(store._audit, "_write_batch", flaky_write)
        with pytest.raises(sqlite3.OperationalError):
            store.flush_audit()
        # Next flush commits the same rows in order.
        store.flush_audit()
        whats = [
            r["what"]
            for r in store._db.execute(
                "SELECT what FROM read_audit ORDER BY id"
            ).fetchall()
        ]
        assert whats == ["r1", "r2"]
    finally:
        store.close()


def test_missing_log_or_blob_file_returns_not_found_with_no_audit(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "data", audit_flush_seconds=60.0)
    try:
        gen = store.create_generation(KEY, "transcript.jsonl", LAPTOP, "root")["id"]
        data = b"secret\n"
        store.append(KEY, gen, LAPTOP, 0, data, hashlib.sha256(data).hexdigest(), 1)
        blob = b"blob-secret"
        sha = hashlib.sha256(blob).hexdigest()
        store.put_blob(KEY, "tool-results/x.txt", LAPTOP, blob, sha)
        # Simulate a concurrent purge unlinking files after snapshot start.
        (store.logs_dir / f"{gen}.zst").unlink()
        store.objects.remove(sha)
        with pytest.raises(NotFound, match="generation"):
            store.read_authorized(
                KEY,
                "laptop",
                "all",
                lambda: store.read_log(KEY, gen, 0, len(data)),
                f"log:{gen}",
            )
        with pytest.raises(NotFound, match="version"):
            store.read_authorized(
                KEY,
                "laptop",
                "all",
                lambda: store.read_blob(KEY, "tool-results/x.txt", None),
                "blob:tool-results/x.txt",
            )
        store.flush_audit()
        assert store._db.execute("SELECT COUNT(*) FROM read_audit").fetchone()[0] == 0
    finally:
        store.close()


def test_bounded_read_range_matches_all_slice_boundaries(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    try:
        gen = store.create_generation(KEY, "transcript.jsonl", LAPTOP, "root")["id"]
        chunks = [f"seg-{i:04d}-payload\n".encode() for i in range(250)]
        full = b"".join(chunks)
        offset = 0
        for chunk in chunks:
            store.append(
                KEY, gen, LAPTOP, offset, chunk, hashlib.sha256(chunk).hexdigest(), 0
            )
            offset += len(chunk)
        # Check start=0, mid-segment boundaries, tail slices, and empty slices.
        for start, end in [
            (0, 10),
            (0, len(full)),
            (5, 5),
            (7, 25),
            (len(full) - 100, len(full)),
            (len(full) - 5, len(full)),
            (len(full) // 2 - 3, len(full) // 2 + 40),
        ]:
            assert store.read_log(KEY, gen, start, end) == full[start:end]
        # Fork mid-segment and verify parent + child range reads.
        fork_at = len(chunks[0]) + len(chunks[1]) + 4
        child = store.create_generation(
            KEY, "transcript.jsonl", LAPTOP, "rewrite", parent=gen, fork_offset=fork_at
        )["id"]
        extra = b"rewritten-tail\n"
        store.append(
            KEY, child, LAPTOP, fork_at, extra, hashlib.sha256(extra).hexdigest(), 0
        )
        expected = full[:fork_at] + extra
        assert store.read_log(KEY, child, 0, len(expected)) == expected
        assert (
            store.read_log(KEY, child, fork_at - 10, len(expected))
            == expected[fork_at - 10 :]
        )
        assert (
            store.read_log(KEY, child, fork_at + 2, len(expected))
            == expected[fork_at + 2 :]
        )
    finally:
        store.close()
