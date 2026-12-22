# vim: filetype=python
"""The lock and process kits off Linux: the lock holders from `fcntl` and
`lsof`, the start time and the ancestors of a process from `ps`, and the
environment of the Codex daemon from KERN_PROCARGS2. The tests run on Linux
with fake commands; the parts that Linux also has run for real."""

from __future__ import annotations

import fcntl
import os
import shutil
import struct
import subprocess
import sys
import textwrap
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from hyperspace_client.builtin.agy import hooks as agy_hooks
from hyperspace_client.builtin.agy.adapter import Agy
from hyperspace_client.harness_api import LivenessUnknown
from hyperspace_client.kits import locks as locks_kit
from hyperspace_client.kits import process as process_kit
from hyperspace_harness_codex.driver import procargs_environ

A = "0f9d7c3e-2b0a-4c55-9e7d-1f2a3b4c5d6e"
B = "1f9d7c3e-2b0a-4c55-9e7d-1f2a3b4c5d6e"
C = "2f9d7c3e-2b0a-4c55-9e7d-1f2a3b4c5d6e"


def _lock_dir(tmp_path: Path, *names: str) -> tuple[Path, dict[str, int]]:
    directory = tmp_path / "presence"
    directory.mkdir()
    inodes: dict[str, int] = {}
    for name in names:
        path = directory / f"{name}.lock"
        path.touch()
        inodes[name] = path.stat().st_ino
    (directory / "other.txt").touch()
    return directory, inodes


class FakeLsof:
    """An `lsof -F pi` runner: each pid has these inodes open."""

    def __init__(self, open_files: dict[int, list[int]]) -> None:
        self.open_files = open_files
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        lines: list[str] = []
        for pid, inodes in self.open_files.items():
            lines.append(f"p{pid}")
            for n, inode in enumerate(inodes):
                lines += [f"f{n + 3}", f"i{inode}"]
        return "\n".join(lines) + "\n"


def test_parse_lsof() -> None:
    text = "p10\nfcwd\ni5\nf3\ni7\np11\nf4\ni7\nf5\ni\npx\ni9\n"
    assert locks_kit.parse_lsof(text) == {5: {10}, 7: {10, 11}}


def test_darwin_holders_flock(tmp_path: Path) -> None:
    """An flock has no owner in F_GETLK: the processes that have the file
    open hold it. A file with no lock has no holder, also if it is open."""
    directory, inodes = _lock_dir(tmp_path, A, B, C)
    owners = {A: -1, B: -1, C: None}
    lsof = FakeLsof({100: [inodes[A], 999], 200: [inodes[B], inodes[C]]})
    held = locks_kit.darwin_holders(
        directory, run=lsof, probe=lambda path: owners[path.stem]
    )
    assert held == {100: {A}, 200: {B}}
    assert lsof.calls[0][:5] == ["-n", "-P", "-w", "-F", "pi"]
    assert lsof.calls[0][5] == "--"
    assert sorted(lsof.calls[0][6:]) == sorted(
        str(directory / f"{n}.lock") for n in (A, B)
    )


def test_darwin_holders_pids(tmp_path: Path) -> None:
    """With pids, `lsof` reads only their files, and only they count."""
    directory, inodes = _lock_dir(tmp_path, A, B)
    lsof = FakeLsof({100: [inodes[A]], 200: [inodes[B]]})
    held = locks_kit.darwin_holders(
        directory, pids=[200, 300], run=lsof, probe=lambda _: -1
    )
    assert held == {200: {B}}
    assert lsof.calls == [["-n", "-P", "-w", "-F", "pi", "-p", "200,300"]]
    lsof.calls.clear()
    assert (
        locks_kit.darwin_holders(directory, pids=[], run=lsof, probe=lambda _: -1) == {}
    )
    assert lsof.calls == []


def test_darwin_holders_posix_owner(tmp_path: Path) -> None:
    """A POSIX lock gives its owner: no `lsof`."""
    directory, _ = _lock_dir(tmp_path, A, B)
    lsof = FakeLsof({})
    owners = {A: 4242, B: None}
    held = locks_kit.darwin_holders(
        directory, run=lsof, probe=lambda path: owners[path.stem]
    )
    assert held == {4242: {A}}
    assert lsof.calls == []
    held = locks_kit.darwin_holders(
        directory, pids=[1], run=lsof, probe=lambda path: owners[path.stem]
    )
    assert held == {}


def test_darwin_holders_lsof_fails(tmp_path: Path) -> None:
    directory, _ = _lock_dir(tmp_path, A)

    def fail(args: list[str]) -> str:
        raise OSError("lsof not on the PATH")

    with pytest.raises(OSError):
        locks_kit.darwin_holders(directory, run=fail, probe=lambda _: -1)
    # The adapter cannot tell if a conversation is live.
    agy = Agy(tmp_path, locks=tmp_path / "no-locks")
    with pytest.raises(LivenessUnknown, match="no-locks"):
        agy.holders()


def test_darwin_holders_probe_fails(tmp_path: Path) -> None:
    """A lock file whose check fails can have a holder: `darwin_holders`
    raises, and does not skip the file."""
    directory, _ = _lock_dir(tmp_path, A)

    def fail(path: Path) -> int | None:
        raise OSError("F_GETLK failed")

    def lsof(args: list[str]) -> str:
        raise AssertionError("lsof must not run")

    with pytest.raises(OSError, match="F_GETLK"):
        locks_kit.darwin_holders(directory, run=lsof, probe=fail)


def test_holders_of_a_directory_that_cannot_be_read(tmp_path: Path) -> None:
    """A lock directory that does not exist has no locks. A path that cannot
    be read as a directory is an error: its lock files can have holders."""
    table = tmp_path / "locks"
    table.write_text("")
    assert locks_kit.holders(tmp_path / "missing", locks=table) == {}
    not_a_directory = tmp_path / "presence"
    not_a_directory.write_text("")
    with pytest.raises(OSError):
        locks_kit.holders(not_a_directory, locks=table)
    with pytest.raises(OSError):
        locks_kit.darwin_holders(not_a_directory, probe=lambda _: None)


def test_holders_selects_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, str, object]] = []

    def fake(directory: Path, suffix: str, pids: object) -> dict[int, set[str]]:
        calls.append((directory, suffix, pids))
        return {1: {"x"}}

    monkeypatch.setattr(locks_kit, "darwin_holders", fake)
    missing = tmp_path / "no-locks"
    with pytest.raises(OSError):
        locks_kit.holders(tmp_path, locks=missing)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert locks_kit.holders(tmp_path, locks=missing, pids=[5]) == {1: {"x"}}
    assert calls == [(tmp_path, ".lock", [5])]
    # A /proc/locks file wins on every platform.
    directory, inodes = _lock_dir(tmp_path, A)
    table = tmp_path / "locks"
    table.write_text(f"1: FLOCK  ADVISORY  WRITE 77 00:26:{inodes[A]} 0 EOF\n")
    assert locks_kit.holders(directory, locks=table) == {77: {A}}
    assert locks_kit.holders(directory, locks=table, pids=[78]) == {}


def test_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    table = tmp_path / "locks"
    table.touch()
    missing = tmp_path / "no-locks"
    assert locks_kit.unavailable(table) is None
    assert locks_kit.unavailable(missing) == f"no {missing}"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(locks_kit, "_LSOF_FALLBACK", str(missing))
    assert locks_kit.unavailable(missing) == "lsof not on the PATH"
    tool = tmp_path / "lsof"
    tool.touch(mode=0o755)
    monkeypatch.setattr(locks_kit, "_LSOF_FALLBACK", str(tool))
    assert locks_kit.unavailable(missing) is None


def test_flock_layout_darwin() -> None:
    """`struct flock` on macOS: two off_t, a pid_t and two shorts, 24 bytes
    with no padding."""
    assert struct.calcsize(locks_kit._FLOCK_LAYOUTS["darwin"][0]) == 24


@contextmanager
def _holder(path: Path, how: str) -> Generator[int]:
    """A child process that holds a lock on `path` (`posix` or `flock`)
    until the block ends."""
    lock = (
        "fcntl.lockf(f, fcntl.LOCK_EX)"
        if how == "posix"
        else ("fcntl.flock(f, fcntl.LOCK_EX)")
    )
    script = textwrap.dedent(f"""
        import fcntl, sys
        f = open(sys.argv[1], "r+")
        {lock}
        print("ok", flush=True)
        sys.stdin.read()
    """)
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == "ok\n"
        yield child.pid
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "linux", reason="the Linux struct flock")
def test_lock_owner_real(tmp_path: Path) -> None:
    """F_GETLK on Linux: a POSIX lock gives its owner, an flock is not
    seen, and the check takes no lock."""
    path = tmp_path / "a.lock"
    path.write_text("")
    assert locks_kit.lock_owner(path) is None
    with _holder(path, "posix") as pid:
        assert locks_kit.lock_owner(path) == pid
    with _holder(path, "flock"):
        assert locks_kit.lock_owner(path) is None
    # A file that went away has no lock. A check that fails is an error.
    assert locks_kit.lock_owner(tmp_path / "missing") is None
    link = tmp_path / "link.lock"
    link.symlink_to(path)
    with pytest.raises(OSError):
        locks_kit.lock_owner(link)
    with pytest.raises(OSError, match="sunos5"):
        locks_kit.lock_owner(path, platform="sunos5")
    # The probe took no lock.
    with open(path, "r+") as f:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
def test_darwin_holders_real_lsof(tmp_path: Path) -> None:
    """The real `lsof` output, with a probe that sees an flock with no
    owner, as on macOS."""
    directory, _ = _lock_dir(tmp_path, A, B)
    with _holder(directory / f"{A}.lock", "flock") as pid:
        owners = {A: -1, B: None}
        held = locks_kit.darwin_holders(directory, probe=lambda path: owners[path.stem])
        assert held == {pid: {A}}
        held = locks_kit.darwin_holders(
            directory, pids=[pid, os.getpid()], probe=lambda path: owners[path.stem]
        )
        assert held == {pid: {A}}


def test_process_start_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    out: dict[str, str | None] = {"lstart": "Tue Dec  1 10:00:00 2026\n"}

    def ps(args: list[str]) -> str | None:
        calls.append(args)
        return out["lstart"]

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(process_kit, "_ps", ps)
    assert process_kit.process_start(42) == "Tue Dec  1 10:00:00 2026"
    assert calls == [["-o", "lstart=", "-p", "42"]]
    assert process_kit.started_at(42) == 1796119200.0
    out["lstart"] = None
    assert process_kit.process_start(42) == ""
    assert process_kit.started_at(42) is None
    out["lstart"] = "garbage\n"
    assert process_kit.started_at(42) is None


def test_ancestors_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    table = "  10   9\n   9   8\n   8   1\n   1   0\n  20  21\n  21  20\n bad line\n"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(process_kit, "_ps", lambda args: table)
    assert process_kit.ancestors(10) == [9, 8]
    assert process_kit.ancestors(20) == [21, 20]
    assert process_kit.ancestors(99) == []
    assert process_kit.ancestors(10, limit=1) == [9]
    monkeypatch.setattr(process_kit, "_ps", lambda args: None)
    assert process_kit.ancestors(10) == []


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_ancestors_proc() -> None:
    chain = process_kit.ancestors(os.getpid())
    assert chain[0] == os.getppid()
    assert 1 not in chain
    assert process_kit.process_start(os.getpid()).isdigit()


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_agy_process_is_the_nearest_holding_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook finds the agy process among its ancestors only, with the
    holders of those pids."""
    (tmp_path / "presence").mkdir()
    lock = tmp_path / "presence" / f"{A}.lock"
    lock.touch()
    ino = lock.stat().st_ino
    chain = process_kit.ancestors(os.getpid())
    if len(chain) < 2:
        pytest.skip("needs a grandparent")
    table = tmp_path / "locks"
    table.write_text(
        f"1: FLOCK  ADVISORY  WRITE {chain[1]} 00:26:{ino} 0 EOF\n"
        f"2: FLOCK  ADVISORY  WRITE 4194999 00:26:{ino} 0 EOF\n"
    )
    agy = Agy(tmp_path, locks=table)
    seen: list[object] = []
    real = agy.holders

    def holders(pids: object = None) -> dict[int, set[str]]:
        seen.append(pids)
        return real(pids)  # type: ignore[arg-type]

    monkeypatch.setattr(agy, "holders", holders)
    assert agy_hooks.agy_process(agy, A) == chain[1]
    assert seen == [chain]
    assert agy_hooks.agy_process(agy, B) == os.getppid()
    # With locks that cannot be read, the hook takes its parent.
    agy.locks = tmp_path / "no-locks"
    monkeypatch.setattr(sys, "platform", "linux")
    assert agy_hooks.agy_process(agy, A) == os.getppid()


def test_procargs_environ() -> None:
    argc = (2).to_bytes(4, sys.byteorder)
    data = (
        argc
        + b"/usr/local/bin/codex\0\0\0\0"
        + b"codex\0app-server\0"
        + b"HOME=/Users/u\0CLAUDE_CODE_SESSION_ID=x\0\0"
        + b"ptr_munge=\0main_stack=\0"
    )
    assert procargs_environ(data) == [
        b"HOME=/Users/u",
        b"CLAUDE_CODE_SESSION_ID=x",
    ]
    assert procargs_environ(argc + b"/bin/x\0\0a\0b\0") == []
    assert procargs_environ(argc + b"/bin/x\0\0a\0") is None
    assert procargs_environ(argc + b"/bin/x") is None
    assert procargs_environ(b"\0") is None
