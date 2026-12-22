# vim: filetype=python
"""The restorer of the Codex plugin: the paths of a restore, the compressed
copies, the move aside, the rollouts of a fork, and the index row after a
restore (see "Restorer" in "The
Codex plugin" of the harness plugins spec)."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from codex_rollouts import (
    FORK,
    ROOT,
    WS,
    fork_meta,
    index,
    index_rows,
    line,
    meta,
    name,
    turn,
    write,
)
from hyperspace_client.harness_api import (
    SURRENDERED,
    Fork,
    LivenessUnknown,
    LocalSession,
    RestoreRefused,
    locks_unavailable,
)
from hyperspace_client.state import State
from hyperspace_harness_codex import rollout
from hyperspace_harness_codex.driver import LOCK_DIR
from hyperspace_harness_codex.index import Row
from hyperspace_harness_codex.restore import CodexRestorer

# The rollout ids of two reverts, and the id of a fork.
REVERT = "019b2a10-0000-7000-8000-0000000000a1"
REVERT2 = "019b2a10-0000-7000-8000-0000000000a2"
NEW = "4f6e2b0a-8c1d-4e2f-9a3b-5c6d7e8f9a0b"
LATER = "2026-12-14T11-00-00"
LATEST = "2026-12-14T12-00-00"


def rel(file_name: str) -> str:
    return f"rollouts/{file_name}"


def first_meta(data: bytes) -> dict[str, object]:
    found = rollout.first_meta(data)
    assert found is not None
    return found


def test_the_main_log_is_the_newest_rollout(tmp_path: Path) -> None:
    restorer = CodexRestorer(tmp_path)
    paths = [
        rel(name(ROOT)),
        rel(name(ROOT, LATER, REVERT)),
        rel(name(ROOT, LATER)),
        "rollouts/not-a-rollout.jsonl",
        "other/file",
    ]
    # The same time: the larger rollout id is the newer (X-30).
    assert restorer.main_log(paths) == rel(name(ROOT, LATER, REVERT))
    assert restorer.main_log(["other/file"]) is None


def test_the_paths_of_a_restore(tmp_path: Path) -> None:
    restorer = CodexRestorer(tmp_path)
    target = restorer.restore_target(ROOT, "/ws", rel(name(ROOT, LATER, REVERT)))
    day = tmp_path / "sessions" / "2026" / "12" / "14"
    assert target == day / name(ROOT, LATER, REVERT)
    assert restorer.restore_path(target, rel(name(ROOT))) == day / name(ROOT)
    # A rollout of a different thread, or a path that is not a rollout.
    assert restorer.restore_path(target, rel(name(FORK))) is None
    assert restorer.restore_path(target, rel(name(ROOT)) + ".zst") is None
    assert restorer.restore_path(target, f"rollouts/../{name(ROOT)}") is None
    with pytest.raises(RestoreRefused):
        restorer.restore_target(ROOT, "/ws", rel(name(FORK)))


def test_a_stub_has_no_response_item(tmp_path: Path) -> None:
    restorer = CodexRestorer(tmp_path)
    assert restorer.is_stub_data(meta(ROOT))
    assert not restorer.is_stub_data(meta(ROOT) + turn("a", "b"))
    # A revert writes only a `session_meta`, which points into the history.
    assert not restorer.is_stub_data(revert_meta(ROOT, ROOT))
    write(tmp_path, name(ROOT, LATER, REVERT), revert_meta(ROOT, ROOT))
    [session] = restorer.discover()
    assert not restorer.is_stub(session)


def test_the_local_copies_have_their_plain_names(tmp_path: Path) -> None:
    data = meta(ROOT) + turn("a", "b")
    path = write(tmp_path, name(ROOT), data, compressed=True)
    restorer = CodexRestorer(tmp_path)
    plain = path.with_name(name(ROOT))
    assert restorer.find_transcripts(ROOT) == [plain]
    assert restorer.transcript_index() == {ROOT: [plain]}
    assert restorer.find_transcripts(FORK) == []


def test_a_copy_at_the_restore_paths_is_not_a_different_copy(tmp_path: Path) -> None:
    """The index names an older rollout than the main log of the server,
    but each local rollout, also a compressed one, is at its restore
    path."""
    first = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"), compressed=True)
    index(tmp_path, [(ROOT, str(first), None, None)])
    restorer = CodexRestorer(tmp_path)
    paths = [rel(name(ROOT)), rel(name(ROOT, LATER, REVERT))]
    target = restorer.restore_target(ROOT, "/ws", paths[1])
    assert restorer.find_transcripts(ROOT) != [target]
    assert restorer.other_copies(ROOT, target, paths) == []
    assert restorer.other_copies(FORK, target, paths) == []


def test_a_copy_with_a_rollout_that_is_not_restored_is_different(
    tmp_path: Path,
) -> None:
    """A local rollout that the server does not have, or a rollout at a
    different place, makes the copy different."""
    first = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    local = write(tmp_path, name(ROOT, LATEST, REVERT2), meta(ROOT))
    index(tmp_path, [(ROOT, str(first), None, None)])
    restorer = CodexRestorer(tmp_path)
    paths = [rel(name(ROOT)), rel(name(ROOT, LATER, REVERT))]
    target = restorer.restore_target(ROOT, "/ws", paths[1])
    assert restorer.other_copies(ROOT, target, paths) == [first]

    local.unlink()
    archived = tmp_path / "archived_sessions" / first.name
    archived.parent.mkdir()
    first.rename(archived)
    index(tmp_path, [(ROOT, str(archived), None, None)])
    assert restorer.other_copies(ROOT, target, paths) == [archived]


def test_a_compressed_copy_with_the_same_bytes_goes_after_the_restore(
    tmp_path: Path,
) -> None:
    data = meta(ROOT) + turn("a", "b")
    packed = write(tmp_path, name(ROOT), data, compressed=True)
    restorer = CodexRestorer(tmp_path)
    more = data + turn("c", "d")
    step = restorer.prepare_restore(ROOT, "/ws", {rel(name(ROOT)): more}, False)
    assert step is not None
    step.commit()
    assert packed.exists()
    step.done()
    assert not packed.exists()


def test_a_different_compressed_copy_needs_force(tmp_path: Path) -> None:
    packed = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"), compressed=True)
    restorer = CodexRestorer(tmp_path)
    other = {rel(name(ROOT)): meta(ROOT) + turn("x", "y")}
    with pytest.raises(RestoreRefused, match="differs from the backup"):
        restorer.prepare_restore(ROOT, "/ws", other, False)
    step = restorer.prepare_restore(ROOT, "/ws", other, True)
    assert step is not None
    step.commit()
    assert not packed.exists()
    [aside] = [p for p in packed.parent.iterdir() if SURRENDERED in p.name]
    step.rollback()
    assert packed.exists() and not aside.exists()


def test_no_compressed_copy_needs_no_step(tmp_path: Path) -> None:
    write(tmp_path, name(ROOT), meta(ROOT))
    restorer = CodexRestorer(tmp_path)
    data = {rel(name(ROOT)): meta(ROOT) + turn("a", "b")}
    assert restorer.prepare_restore(ROOT, "/ws", data, False) is None


def test_the_move_aside_renames_each_rollout(tmp_path: Path) -> None:
    first = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"), compressed=True)
    second = write(tmp_path, name(ROOT, LATER, REVERT), meta(ROOT))
    other = write(tmp_path, name(FORK), fork_meta(FORK, ROOT))
    # No process holds a lock. The file works also on a host with no
    # /proc/locks.
    locks = tmp_path / "locks"
    locks.write_text("")
    restorer = CodexRestorer(tmp_path, locks=locks)
    state = State(tmp_path / "state")
    try:
        moved = restorer.move_aside(restorer.find_transcripts(ROOT)[0], state)
    finally:
        state.close()
    # The main log comes first: it is the copy to show to the user.
    assert [old for old, _ in moved] == [second, first]
    assert all(SURRENDERED in new.name and new.exists() for _, new in moved)
    assert restorer.logs(ROOT) == []
    assert other.exists()


def test_the_move_aside_refuses_a_thread_whose_lock_is_held(tmp_path: Path) -> None:
    """The refusal on each host: a locks file in the format of `/proc/locks`
    gives a holder of the lock of the thread."""
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    (tmp_path / LOCK_DIR).mkdir()
    lock = tmp_path / LOCK_DIR / f"{ROOT}.lock"
    lock.touch()
    locks = tmp_path / "locks"
    inode = lock.stat().st_ino
    locks.write_text(f"1: FLOCK  ADVISORY  WRITE {os.getpid()} 00:2a:{inode} 0 EOF\n")
    restorer = CodexRestorer(tmp_path, locks=locks)
    assert restorer.is_running(ROOT)
    state = State(tmp_path / "state")
    try:
        with pytest.raises(OSError, match="loaded"):
            restorer.move_aside(restorer.find_transcripts(ROOT)[0], state)
        assert restorer.logs(ROOT)
        locks.write_text("")
        assert not restorer.is_running(ROOT)
        restorer.move_aside(restorer.find_transcripts(ROOT)[0], state)
    finally:
        state.close()
    assert restorer.logs(ROOT) == []


def test_the_move_aside_refuses_a_thread_whose_locks_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no locks file, `is_running` raises `LivenessUnknown`, and
    `move_aside` refuses."""
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    (tmp_path / LOCK_DIR).mkdir()
    (tmp_path / LOCK_DIR / f"{ROOT}.lock").touch()
    # Force the Linux lock source. On macOS, `holders` reads `lsof` if the
    # file is missing.
    monkeypatch.setattr(sys, "platform", "linux")
    restorer = CodexRestorer(tmp_path, locks=tmp_path / "no-locks")
    with pytest.raises(LivenessUnknown, match=f"{ROOT} loaded: no .*no-locks"):
        restorer.is_running(ROOT)
    state = State(tmp_path / "state")
    try:
        with pytest.raises(LivenessUnknown):
            restorer.move_aside(restorer.find_transcripts(ROOT)[0], state)
    finally:
        state.close()
    assert restorer.logs(ROOT)


# The restorer must see a real flock. The host must tell which process holds
# it: Linux needs `/proc/locks`, macOS needs `lsof`.
@pytest.mark.skipif(locks_unavailable() is not None, reason="cannot read locks")
def test_the_move_aside_refuses_a_loaded_thread(tmp_path: Path) -> None:
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    restorer = CodexRestorer(tmp_path)
    locks = tmp_path / LOCK_DIR
    locks.mkdir()
    fd = os.open(locks / f"{ROOT}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert restorer.is_running(ROOT)
        state = State(tmp_path / "state")
        try:
            with pytest.raises(OSError, match="loaded"):
                restorer.move_aside(restorer.find_transcripts(ROOT)[0], state)
        finally:
            state.close()
    finally:
        os.close(fd)
    assert not restorer.is_running(ROOT)
    assert restorer.logs(ROOT)


def test_the_resume_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    restorer = CodexRestorer(tmp_path, "codex", ["--model", "m"])
    assert restorer.resume_argv(ROOT) == ["codex", "resume", "--model", "m", ROOT]
    monkeypatch.setenv("CODEX_HOME", "/elsewhere")
    assert restorer.resume_argv(ROOT)[:2] == ["env", f"CODEX_HOME={tmp_path}"]


def plan(*paths: str, main: str) -> Fork:
    return Fork(ROOT, NEW, main, paths)


def test_a_fork_renames_the_rollouts(tmp_path: Path) -> None:
    restorer = CodexRestorer(tmp_path)
    fork = plan(rel(name(ROOT)), rel(name(ROOT, LATER, REVERT)), main="")
    assert restorer.fork_path(rel(name(ROOT)), fork) == rel(name(NEW))
    renamed = restorer.fork_path(rel(name(ROOT, LATER, REVERT)), fork)
    parsed = rollout.parse_name(renamed.removeprefix("rollouts/"))
    assert parsed is not None
    assert (parsed.thread, parsed.stamp) == (NEW, LATER)
    # A new rollout id, the same for each call, so that the history base
    # of a later rollout of the fork names it.
    assert parsed.rollout not in (None, REVERT)
    assert restorer.fork_path(rel(name(ROOT, LATER, REVERT)), fork) == renamed
    with pytest.raises(RestoreRefused):
        restorer.fork_path(rel(name(FORK)), fork)


def revert_meta(thread: str, base: str) -> bytes:
    """The `session_meta` of the rollout of a revert, which points into the
    rollout `base` (X-28)."""
    history = {"thread_id": base, "end_ordinal_exclusive": 7, "end_byte_offset": 99}
    return meta(thread, history_base=history)


def test_a_fork_keeps_the_offsets_of_the_history_bases(tmp_path: Path) -> None:
    """The source: the first rollout, a revert into it, and a second revert
    into the first revert. Only the main log gets `forked_from_id`."""
    restorer = CodexRestorer(tmp_path)
    first = rel(name(ROOT))
    middle = rel(name(ROOT, LATER, REVERT))
    last = rel(name(ROOT, LATEST, REVERT2))
    fork = plan(first, middle, last, main=last)
    data = {
        first: meta(ROOT) + turn("a", "b"),
        middle: revert_meta(ROOT, ROOT) + turn("c", "d"),
        last: revert_meta(ROOT, REVERT) + turn("e", "f"),
    }
    out = {p: restorer.fork_log(p, d, fork) for p, d in data.items()}
    for path in (first, middle):
        assert len(out[path]) == len(data[path])
        assert first_meta(out[path])["id"] == NEW
        assert "forked_from_id" not in first_meta(out[path])
        # The records after the first line do not change.
        assert out[path].split(b"\n", 1)[1] == data[path].split(b"\n", 1)[1]
    assert first_meta(out[middle])["history_base"] == {
        "thread_id": NEW,
        "end_ordinal_exclusive": 7,
        "end_byte_offset": 99,
    }
    main = first_meta(out[last])
    assert main["id"] == NEW
    assert main["forked_from_id"] == ROOT
    middle_name = restorer.fork_path(middle, fork).removeprefix("rollouts/")
    parsed = rollout.parse_name(middle_name)
    assert parsed is not None
    assert main["history_base"]["thread_id"] == parsed.rollout  # type: ignore[index]


def test_a_fork_keeps_the_base_in_a_different_thread(tmp_path: Path) -> None:
    restorer = CodexRestorer(tmp_path)
    source = rel(name(FORK))
    fork = Fork(FORK, NEW, source, (source,))
    out = restorer.fork_log(source, fork_meta(FORK, ROOT) + turn("a", "b"), fork)
    found = first_meta(out)
    assert (found["id"], found["forked_from_id"]) == (NEW, FORK)
    assert found["history_base"]["thread_id"] == ROOT  # type: ignore[index]
    assert restorer.fork_metadata({"bases": [ROOT], "title": "t"}) == {"bases": [ROOT]}
    assert restorer.fork_metadata({}) == {}


def test_a_fork_needs_a_session_meta(tmp_path: Path) -> None:
    restorer = CodexRestorer(tmp_path)
    path = rel(name(ROOT))
    with pytest.raises(RestoreRefused):
        restorer.fork_log(path, turn("a", "b"), plan(path, main=path))


def test_the_bases_of_a_revert_into_a_fork(tmp_path: Path) -> None:
    """A fork whose revert points into the revert of its parent: the base
    is the parent, which the rollout id names only in a file name."""
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    write(tmp_path, name(ROOT, LATER, REVERT), revert_meta(ROOT, ROOT))
    write(tmp_path, name(FORK, LATEST), revert_meta(FORK, REVERT))
    restorer = CodexRestorer(tmp_path)
    session = LocalSession("codex", FORK, restorer.logs(FORK)[0])
    assert restorer.session_metadata(session) == {"bases": [ROOT]}
    # A revert into its own thread is not a dependency.
    own = LocalSession("codex", ROOT, restorer.logs(ROOT)[0])
    assert restorer.session_metadata(own) == {}


def test_after_restore_needs_the_daemon_only_for_a_new_directory(
    tmp_path: Path,
) -> None:
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    restorer = CodexRestorer(tmp_path, "/nonexistent/codex")
    restorer.after_restore(ROOT, WS)
    with pytest.raises(OSError):
        restorer.after_restore(ROOT, "/elsewhere")
    # The settings that a resume in "/elsewhere" wrote (X-31). The event of
    # a different thread, in a copy, does not count.
    settings = {"type": "thread_settings_applied", "thread_settings": {}}
    other = {**settings, "thread_id": FORK, "thread_settings": {"cwd": "/x"}}
    own = {**settings, "thread_id": ROOT, "thread_settings": {"cwd": "/elsewhere"}}
    path = restorer.logs(ROOT)[0]
    with open(path, "ab") as f:
        f.write(line("event_msg", own) + line("event_msg", other))
    restorer.after_restore(ROOT, "/elsewhere")


# --- The index ---------------------------------------------------------------------


def test_after_restore_makes_the_index_name_the_newest_rollout(
    tmp_path: Path,
) -> None:
    """A row that names an older rollout, as after a revert on a different
    host: Codex resumes the rollout of the row (X-33)."""
    first = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    second = write(tmp_path, name(ROOT, LATER, REVERT), revert_meta(ROOT, ROOT))
    index(tmp_path, [(ROOT, str(first), "a", "Bug hunt")])
    restorer = CodexRestorer(tmp_path, "/nonexistent/codex")
    restorer.after_restore(ROOT, WS)
    assert index_rows(tmp_path)[ROOT] == (str(second), 0)
    # The name that the user set stays.
    assert restorer.index.get(ROOT) == Row(str(second), "a", "Bug hunt")
    assert restorer.find_transcripts(ROOT) == [second]


def test_after_restore_replaces_a_missing_or_archived_rollout(tmp_path: Path) -> None:
    path = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    gone = tmp_path / "archived_sessions" / name(ROOT)
    index(tmp_path, [(ROOT, str(gone), None, None)], archived=True)
    CodexRestorer(tmp_path, "/nonexistent/codex").after_restore(ROOT, WS)
    assert index_rows(tmp_path)[ROOT] == (str(path), 0)


def test_after_restore_keeps_a_correct_row_and_no_row(tmp_path: Path) -> None:
    path = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    write(tmp_path, name(FORK), fork_meta(FORK, ROOT) + turn("c", "d"))
    index(tmp_path, [(ROOT, str(path), None, None)])
    db = tmp_path / "state_5.sqlite"
    before = db.stat().st_mtime_ns
    restorer = CodexRestorer(tmp_path, "/nonexistent/codex")
    restorer.after_restore(ROOT, WS)
    restorer.after_restore(FORK, WS)
    # Codex adds the row of FORK when it finds the rollout (X-30).
    assert index_rows(tmp_path) == {ROOT: (str(path), 0)}
    assert db.stat().st_mtime_ns == before


def test_after_restore_with_an_unknown_index(tmp_path: Path) -> None:
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    db = sqlite3.connect(tmp_path / "state_5.sqlite")
    db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, title, name)")
    db.execute("INSERT INTO threads VALUES (?, '/gone', NULL, NULL)", (ROOT,))
    db.commit()
    db.close()
    restorer = CodexRestorer(tmp_path, "/nonexistent/codex")
    with pytest.raises(OSError, match="cannot update the Codex index: unknown"):
        restorer.after_restore(ROOT, WS)
