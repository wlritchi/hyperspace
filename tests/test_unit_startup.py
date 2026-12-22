# vim: filetype=python
"""The startup log and the search sweep that runs after the listen."""

import logging
import sqlite3
import sys
from pathlib import Path

import pytest

from search import _MIGRATIONS, SEARCH_FILE, Owner, SearchIndex
from startup import StartupLog, process_age, read_bytes, start_search_sweep
from store import Store

LOG = logging.getLogger("hyperspace.test")


def orphan_text(store: Store) -> None:
    """Search data of a generation that is not in the index, as a stop
    between the commit of a purge and the deletion of its search data leaves
    it."""
    store.search_index().put_text(
        Owner("acct", "claude-code", "s1"),
        "gen_purged",
        0,
        9,
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [{"start": 0, "end": 9, "role": "agent", "text": "orphan"}],
        },
    )


def test_the_sweep_runs_in_a_thread(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store(tmp_path / "data")
    orphan_text(store)
    assert store.search_index().generations() == {"gen_purged"}
    with caplog.at_level(logging.INFO, LOG.name):
        thread = start_search_sweep(store, LOG)
        thread.join(30)
    assert not thread.is_alive()
    assert store.search_index().generations() == set()
    assert "deleted the search data of 1 purged generations" in caplog.text
    assert "the sweep of the search data:" in caplog.text
    store.close()


def test_a_failed_sweep_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "data")

    def locked() -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "sweep_search", locked)
    start_search_sweep(store, LOG).join(30)
    assert "the sweep of the search data failed" in caplog.text
    store.close()


def test_each_step_is_logged_with_its_time(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, LOG.name):
        startup = StartupLog(LOG)
        with startup.step("open the index"):
            pass
        startup.done()
    lines = [r.getMessage() for r in caplog.records]
    assert any(line.startswith("startup: open the index: ") for line in lines)
    assert any(line.startswith("startup: all steps before listen: ") for line in lines)
    if sys.platform == "linux":
        assert lines[0].startswith("startup: python start and imports: ")
        assert all("bytes from storage" in line for line in lines)


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_the_process_counters() -> None:
    read = read_bytes()
    assert read is not None and read >= 0
    age = process_age()
    assert age is not None and 0 < age < 24 * 3600


def test_a_search_migration_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, "search"):
        SearchIndex(tmp_path / SEARCH_FILE)
    n = len(_MIGRATIONS)
    assert f"migrating the search data from version 0 to {n}" in caplog.text
    assert "migrated the search data in " in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO, "search"):
        SearchIndex(tmp_path / SEARCH_FILE)
    assert "migrat" not in caplog.text
