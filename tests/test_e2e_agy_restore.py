# vim: filetype=python
"""Restore of agy sessions against an in-process server (see the agy restore
spec): the backup of the conversation database as a row log, a restore on a
second host in a different workspace, the child sessions of subagents, the
refusal of a different local copy, the restore of held sessions after a
restart of a runner, and the driver's restore with `--resume-held`. No real
`agy` runs: the databases come from `agy_db_fixture`."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from _hs import Server, make_server
from agy_db_fixture import add_step, make_db
from hyperspace_client.adapters import agy_db
from hyperspace_client.adapters.agy import LOG, ROWS, Agy
from hyperspace_client.agy_driver import AgyDriver, Tmux
from hyperspace_client.api import ApiError
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_client.teleport import TeleportError, fork, restore, restore_held

ROOT = "4444bddc-7a7d-4e46-babf-0af101212e59"
CHILD = "29d5a2b4-d07d-45ab-9ff9-e8c3db843099"
LAPTOP_WS = "/home/user/project"
RUNNER_WS = "/workspace/project"


@dataclass
class Host:
    name: str
    data: Path
    ctx: Context

    @property
    def agy(self) -> Agy:
        adapter = self.ctx.adapter
        assert isinstance(adapter, Agy)
        return adapter


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(
        tmp_path / "server",
        hosts={
            "laptop": ("laptop", {"append", "read", "grant"}, "all"),
            "runner": ("runner-1", {"append", "read", "grant"}, "all"),
        },
    )
    yield s
    s.close()


def make_host(server: Server, tmp_path: Path, name: str, host: str) -> Host:
    # `<data>` is `~/.gemini/antigravity-cli`; the project files are next
    # to it, in `~/.gemini/config`.
    data = tmp_path / name / ".gemini" / "antigravity-cli"
    data.mkdir(parents=True)
    ctx = Context(
        api=server.api(name),
        state=State(tmp_path / name / "state"),
        adapter=Agy(
            data, agy="hyperspace-test-no-agy", state_dir=tmp_path / name / "state"
        ),
        host=host,
    )
    register_host(ctx, force=True)
    return Host(host, data, ctx)


@pytest.fixture
def laptop(server: Server, tmp_path: Path) -> Iterator[Host]:
    h = make_host(server, tmp_path, "laptop", "laptop")
    yield h
    h.ctx.state.close()


@pytest.fixture
def runner(server: Server, tmp_path: Path) -> Iterator[Host]:
    h = make_host(server, tmp_path, "runner", "runner-1")
    yield h
    h.ctx.state.close()


def conversation(data: Path, sid: str, workspace: str, parent: str | None) -> None:
    """A conversation as agy 1.5.22 keeps it: the log, the database, side
    files, and its row in agy's index."""
    make_db(data / "conversations" / f"{sid}.db", sid, workspace)
    gen = data / "brain" / sid / ".system_generated"
    (gen / "logs").mkdir(parents=True)
    steps = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-11T17:00:00Z"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "ok"},
    ]
    (gen / "logs" / LOG).write_text("".join(json.dumps(s) + "\n" for s in steps))
    (gen / "steps" / "1").mkdir(parents=True)
    (gen / "steps" / "1" / "output.txt").write_text("tool output")
    if parent is not None:
        sub = data / "brain" / parent / ".system_generated" / "subagents"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / f"{sid}.json").write_text(json.dumps({"conversationId": sid}))
    index = sqlite3.connect(data / "conversation_summaries.db")
    index.execute(
        "CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id text"
        " PRIMARY KEY, title text, workspace_uris text, parent_conversation_id text)"
    )
    index.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
        (sid, f"title {sid[:4]}", json.dumps([f"file://{workspace}"]), parent or ""),
    )
    index.commit()
    index.close()


def back_up(host: Host) -> None:
    for session in host.agy.discover():
        result = Syncer(host.ctx, session, LAPTOP_WS).run()
        assert not result.errors, result.errors


def server_rows(host: Host, sid: str) -> bytes:
    api = host.ctx.api
    entry = next(f for f in api.manifest("agy", sid)["files"] if f["path"] == ROWS)
    assert entry["kind"] == "log"
    active = next(g for g in entry["generations"] if g["id"] == entry["active"])
    return api.read_log("agy", sid, active["id"], 0, active["length"])


@pytest.fixture
def backed_up(laptop: Host) -> Host:
    conversation(laptop.data, ROOT, LAPTOP_WS, None)
    conversation(laptop.data, CHILD, LAPTOP_WS, ROOT)
    back_up(laptop)
    return laptop


def test_backup_has_the_rows_and_the_side_files(backed_up: Host) -> None:
    paths = {
        f["path"]: f["kind"] for f in backed_up.ctx.api.manifest("agy", ROOT)["files"]
    }
    assert paths == {
        LOG: "log",
        ROWS: "log",
        "brain/.system_generated/steps/1/output.txt": "blob",
        f"brain/.system_generated/subagents/{CHILD}.json": "blob",
    }
    db = backed_up.data / "conversations" / f"{ROOT}.db"
    assert agy_db.same(agy_db.replay(server_rows(backed_up, ROOT)), agy_db.read(db))
    # A new step reaches the server with the next sync.
    add_step(db, ROOT, 2)
    back_up(backed_up)
    assert agy_db.same(agy_db.replay(server_rows(backed_up, ROOT)), agy_db.read(db))


def test_restore_in_a_new_workspace(backed_up: Host, runner: Host) -> None:
    result = restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    assert result.children == [CHILD]
    assert result.failed_children == []
    for sid in (ROOT, CHILD):
        db = runner.data / "conversations" / f"{sid}.db"
        restored = agy_db.read(db)
        source = agy_db.read(backed_up.data / "conversations" / f"{sid}.db")
        # Only the workspace differs (R-7).
        assert agy_db.workspace_uri(restored) == f"file://{RUNNER_WS}"
        assert agy_db.workspace_uri(source) == f"file://{LAPTOP_WS}"
        agy_db.set_workspace(source, sid, f"file://{RUNNER_WS}")
        assert agy_db.same(restored, source)
        assert (runner.agy.log_path(sid)).read_bytes() == (
            backed_up.agy.log_path(sid)
        ).read_bytes()
        out = runner.agy.brain_dir(sid) / ".system_generated" / "steps" / "1"
        assert (out / "output.txt").read_text() == "tool output"
        assert runner.agy.find_transcripts(sid) == [runner.agy.log_path(sid)]
    assert (
        runner.agy.brain_dir(ROOT) / ".system_generated" / "subagents" / f"{CHILD}.json"
    ).exists()
    project = runner.data.parent / "config" / "projects" / "default-cli-project.json"
    assert json.loads(project.read_text())["id"] == "default-cli-project"
    assert runner.agy.resume_argv(ROOT) == [
        "hyperspace-test-no-agy",
        "--conversation",
        ROOT,
    ]
    # The next sync sends the new workspace of the database, and nothing else
    # of it.
    before = server_rows(runner, ROOT)
    [session] = [s for s in runner.agy.discover() if s.session_id == ROOT]
    assert not Syncer(runner.ctx, session, RUNNER_WS).run().errors
    after = server_rows(runner, ROOT)
    assert after.startswith(before)
    [record] = [json.loads(line) for line in after[len(before) :].splitlines()]
    assert (record["op"], record["table"]) == ("put", "trajectory_metadata_blob")
    lease = runner.ctx.api.manifest("agy", ROOT)["state"]["lease"]
    assert (lease["state"], lease["host"]) == ("held", "runner-1")


def test_restore_again_changes_nothing(backed_up: Host, runner: Host) -> None:
    restore(runner.ctx, runner.agy, ROOT, LAPTOP_WS, steal=True)
    db = runner.data / "conversations" / f"{ROOT}.db"
    inode = db.stat().st_ino
    restore(runner.ctx, runner.agy, ROOT, LAPTOP_WS)
    assert db.stat().st_ino == inode


def test_a_different_local_database(backed_up: Host, runner: Host) -> None:
    db = runner.data / "conversations" / f"{ROOT}.db"
    make_db(db, ROOT, RUNNER_WS, steps=5)
    with pytest.raises(TeleportError, match="--force"):
        restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    # The refusal changed nothing.
    assert len(agy_db.read(db).rows) > 0
    assert not runner.agy.log_path(ROOT).exists()
    # A read leaves an empty WAL and its index (R-10).
    assert sorted(p.name for p in db.parent.iterdir()) == [
        f"{ROOT}.db",
        f"{ROOT}.db-shm",
        f"{ROOT}.db-wal",
    ]
    restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True, force=True)
    names = sorted(p.name for p in db.parent.iterdir() if p.name.startswith(ROOT))
    assert f"{ROOT}.db" in names
    assert any(".hyperspace-surrendered-" in n for n in names)


def test_failed_lease_request_rolls_back(
    backed_up: Host, runner: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The laptop holds the lease: with no --steal, the lease request is not
    # sent; with a refused request, the files go away again.
    def refused(*args: object, **kwargs: object) -> None:
        raise ApiError(409, "lease_held", "held")

    monkeypatch.setattr(runner.ctx.api, "teleport", refused)
    with pytest.raises(ApiError):
        restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    assert not (runner.data / "conversations" / f"{ROOT}.db").exists()
    assert not runner.agy.log_path(ROOT).exists()
    assert not (runner.data.parent / "config" / "projects").exists() or not any(
        (runner.data.parent / "config" / "projects").iterdir()
    )


def test_held_restore_after_a_restart(
    backed_up: Host, runner: Host, server: Server, tmp_path: Path
) -> None:
    restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    # The pod restarts: the data directory is gone; the state is not.
    shutil.rmtree(runner.data.parent.parent / ".gemini")
    runner.data.mkdir(parents=True)
    assert runner.agy.find_transcripts(ROOT) == []
    result = restore_held(runner.ctx, runner.agy, "/somewhere/else")
    assert (result.restored, result.failed) == (2, [])
    db = runner.data / "conversations" / f"{ROOT}.db"
    assert agy_db.workspace_uri(agy_db.read(db)) == f"file://{RUNNER_WS}"
    assert runner.agy.find_transcripts(CHILD)
    # Nothing to do the second time.
    assert restore_held(runner.ctx, runner.agy, RUNNER_WS).restored == 0


def test_driver_restores_held_sessions(
    backed_up: Host, runner: Host, tmp_path: Path
) -> None:
    restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    shutil.rmtree(runner.data / "conversations")
    driver = AgyDriver(
        runner.ctx,
        runner.agy,
        Tmux(tmp_path / "tmux.conf", "hs-test-unused"),
        60,
        resume_held=True,
        workspace=RUNNER_WS,
    )
    driver.restore()
    assert runner.agy.has_conversation(ROOT)
    assert runner.agy.has_conversation(CHILD)
    # After a restore with no failure, the driver does not restore again.
    shutil.rmtree(runner.data / "conversations")
    driver.restore()
    assert not runner.agy.has_conversation(ROOT)


def steps_of(snap: agy_db.Snapshot) -> dict[agy_db.Key, dict[str, agy_db.Value]]:
    return {k: r for k, r in snap.rows.items() if k[0] == "steps"}


def test_fork(backed_up: Host, runner: Host) -> None:
    """A fork with no agy process: the database of the fork is the one that
    agy's `/fork` makes, the log has the history, and the fork restores as
    any session (see "Fork" in the agy restore spec)."""
    result = fork(runner.ctx, runner.agy, ROOT, RUNNER_WS)
    new = result.new_id
    assert new != ROOT
    assert result.transcript == runner.agy.log_path(new)
    source = agy_db.read(backed_up.data / "conversations" / f"{ROOT}.db")
    db = runner.data / "conversations" / f"{new}.db"
    copy = agy_db.read(db)
    [trajectory] = [r for k, r in copy.rows.items() if k[0] == "trajectory_meta"]
    assert trajectory["cascade_id"] == new
    assert agy_db.read_parent_ids(db) == [ROOT]
    assert steps_of(copy) == steps_of(source)
    assert agy_db.workspace_uri(copy) == f"file://{RUNNER_WS}"
    assert result.transcript.read_bytes() == backed_up.agy.log_path(ROOT).read_bytes()
    out = runner.agy.brain_dir(new) / ".system_generated" / "steps" / "1"
    assert (out / "output.txt").read_text() == "tool output"
    assert runner.agy.find_transcripts(new) == [result.transcript]
    # The fork does not copy the children, and the source does not change.
    assert not runner.agy.has_conversation(ROOT)
    assert not runner.agy.has_conversation(CHILD)
    api = runner.ctx.api
    assert list(api.all_sessions(harness="agy", parent=new)) == []
    manifest = api.manifest("agy", new)
    assert manifest["forked_from"]["session_id"] == ROOT
    assert manifest["metadata"]["title"] == f"title {ROOT[:4]}"
    lease = manifest["state"]["lease"]
    assert (lease["state"], lease["host"]) == ("held", "runner-1")
    # The next sync of the fork finds the source in the database.
    [session] = [s for s in runner.agy.discover() if s.session_id == new]
    assert not Syncer(runner.ctx, session, RUNNER_WS).run().errors
    links = api.manifest("agy", new)["metadata"]["links"]
    assert links["forked_from"] == ROOT


def turn(host: Host, steps: list[int]) -> None:
    """A turn of the agent on `host`: new steps in the log and the db."""
    with host.agy.log_path(ROOT).open("a") as f:
        for idx in steps:
            step = {"step_index": idx, "type": "PLANNER_RESPONSE", "content": host.name}
            f.write(json.dumps(step) + "\n")
    for idx in steps:
        add_step(host.data / "conversations" / f"{ROOT}.db", ROOT, idx)


def test_fork_of_a_branch(backed_up: Host, runner: Host) -> None:
    """In a conflict, the database of a fork comes from the same host as
    the branch of the log."""
    restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    turn(runner, [2])
    [session] = [s for s in runner.agy.discover() if s.session_id == ROOT]
    assert not Syncer(runner.ctx, session, RUNNER_WS).run().errors
    # The laptop was off during the steal, and its user kept working.
    turn(backed_up, [2, 3])
    back_up(backed_up)
    api = runner.ctx.api
    state = api.manifest("agy", ROOT)["state"]
    assert state["state"] == "conflicted"
    with pytest.raises(TeleportError, match="choose a branch"):
        fork(runner.ctx, runner.agy, ROOT, RUNNER_WS)
    for host, steps in (("laptop", 4), ("runner-1", 3)):
        [branch] = [b for b in state["branches"] if b["host"] == host]
        result = fork(runner.ctx, runner.agy, ROOT, RUNNER_WS, branch["generation"])
        copy = agy_db.read(runner.data / "conversations" / f"{result.new_id}.db")
        assert len(steps_of(copy)) == steps
        assert len(result.transcript.read_bytes().splitlines()) == steps


def test_a_backup_with_no_rows(
    laptop: Host, runner: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup from a client older than the row log has only the log."""
    conversation(laptop.data, ROOT, LAPTOP_WS, None)
    original = Agy.files

    def only_the_log(self: Agy, session, metadata):
        return [f for f in original(self, session, metadata) if f.rel_path == LOG]

    monkeypatch.setattr(Agy, "files", only_the_log)
    back_up(laptop)
    monkeypatch.undo()
    with pytest.raises(TeleportError, match="db.jsonl"):
        restore(runner.ctx, runner.agy, ROOT, RUNNER_WS, steal=True)
    assert not runner.agy.log_path(ROOT).exists()
