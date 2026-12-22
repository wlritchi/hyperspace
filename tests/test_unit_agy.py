# vim: filetype=python
"""The agy adapter on fixture files, the /proc/locks parser, the availability
check of the agy driver, its tmux configuration, the settle of its tmux
sessions, the agy settings, and the current session in an agy shell."""

import argparse
import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from agy_db_fixture import add_step, ld, make_db
from hyperspace_client import cli, registry
from hyperspace_client.api import Api
from hyperspace_client.builtin.agy.adapter import DATA_ENV, LOG, Agy
from hyperspace_client.builtin.agy.driver import (
    NEW_PREFIX,
    AgyDriver,
    Settled,
    unavailable,
)
from hyperspace_client.builtin.agy.settings import check_agy_args
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode
from hyperspace_client.config import Config, ConfigError, load
from hyperspace_client.harness_api import (
    SURRENDERED,
    TMUX_CONF,
    Pane,
    Tmux,
    parse_locks,
    tmux_config,
)
from hyperspace_client.state import Cursor, State
from hyperspace_client.sync import Context

SID = "4444bddc-7a7d-4e46-babf-0af101212e59"
SUB = "29d5a2b4-d07d-45ab-9ff9-e8c3db843099"


def step(
    index: int, kind: str, content: str | None = None, **extra: Any
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "step_index": index,
        "source": "MODEL",
        "type": kind,
        "status": "DONE",
        "created_at": f"2026-12-11T17:00:{index:02d}Z",
    }
    if content is not None:
        record["content"] = content
    record.update(extra)
    return record


def prompt(index: int, text: str) -> dict[str, Any]:
    return step(
        index,
        "USER_INPUT",
        f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
        "The current local time is: 2026-12-11T12:00:00-05:00.\n"
        "</ADDITIONAL_METADATA>",
        source="USER_EXPLICIT",
    )


def conversation(
    data: Path,
    sid: str,
    steps: list[dict[str, Any]],
    partial: str = "",
    db: bool = True,
) -> Path:
    log = data / "brain" / sid / ".system_generated" / "logs" / LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(s) + "\n" for s in steps) + partial)
    if db:
        (data / "conversations").mkdir(exist_ok=True)
        (data / "conversations" / f"{sid}.db").write_bytes(b"")
    return log


def metadata(data: Path, entries: dict[str, Any]) -> None:
    path = data / "cache" / "conversation_metadata.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"conversations": entries}))


STEPS = [
    prompt(0, "first question"),
    step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {}}]),
    step(2, "GENERIC", "Command output: ok"),
    step(3, "PLANNER_RESPONSE", "first answer"),
    prompt(4, "second question"),
    step(5, "PLANNER_RESPONSE", "second answer"),
]


def test_discover_and_files(tmp_path: Path) -> None:
    log = conversation(tmp_path, SID, STEPS)
    conversation(tmp_path, SUB, STEPS)
    # A conversation that `agy conversations clean` deleted keeps its log.
    conversation(tmp_path, "f1ab4b11-2868-4837-96a7-0aad23e09f95", STEPS, db=False)
    (tmp_path / "brain" / "not-an-id" / ".system_generated" / "logs").mkdir(
        parents=True
    )
    # A subagent's conversation: agy 1.5.22 marks it internal, with an empty
    # summary.
    metadata(tmp_path, {SUB: {"summary": {}, "is_internal": True}})
    agy = Agy(tmp_path)
    [session] = agy.discover()
    assert (session.harness, session.session_id, session.transcript) == (
        "agy",
        SID,
        log,
    )
    assert agy.session_for_transcript(log) == session
    assert agy.session_for_transcript(tmp_path / "x.jsonl") is None
    # An empty database file gives a row log with an empty schema.
    [f, rows] = agy.files(session, {})
    assert (f.rel_path, f.kind, f.path) == (LOG, "log", log)
    assert (rows.rel_path, rows.kind, rows.path) == (
        "db.jsonl",
        "log",
        agy.rows_path(SID),
    )
    assert agy.rows_path(SID).is_relative_to(tmp_path / "state-home")
    assert agy.find_transcripts(SID) == [log]
    assert agy.conversation_ids() == {SID, SUB}


def test_index_gives_the_parent_and_the_workspace(tmp_path: Path) -> None:
    conversation(tmp_path, SID, STEPS)
    conversation(tmp_path, SUB, STEPS)
    # The cache marks the subagent internal, and the index gives its parent.
    metadata(tmp_path, {SUB: {"summary": {}, "is_internal": True}})
    db = sqlite3.connect(tmp_path / "conversation_summaries.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        "CREATE TABLE conversation_summaries (conversation_id text, title text,"
        " workspace_uris text, parent_conversation_id text, nesting_depth integer)"
    )
    db.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
        [
            (SID, "Top", '["file:///srv/top"]', "", 0),
            (SUB, "", '["file:///srv/top"]', SID, 1),
        ],
    )
    db.commit()
    agy = Agy(tmp_path, agy="hyperspace-test-no-agy")
    found = {s.session_id: s for s in agy.discover()}
    assert set(found) == {SID, SUB}
    assert agy.parent(SUB) == SID and agy.parent(SID) is None
    assert agy.workspace(SID) == "/srv/top"
    assert agy.session_metadata(found[SID]) == {"title": "Top"}
    assert agy.session_metadata(found[SUB]) == {"links": {"parent": SID}}
    db.close()


def test_records_activity_and_metadata(tmp_path: Path) -> None:
    agy = Agy(tmp_path)
    data = b"".join(json.dumps(s).encode() + b"\n" for s in STEPS)
    partial = data + b'{"step_index": 6, "type": "USER'
    # Only complete records go up.
    assert agy.commit_boundary(LOG, partial) == len(data)
    assert agy.activity(LOG, data) == len(STEPS)
    meta = agy.update_metadata({}, LOG, data[: data.index(b"\n") + 1])
    meta = agy.update_metadata(meta, LOG, data[data.index(b"\n") + 1 :])
    assert meta == {
        "record_count": 6,
        "first_timestamp": "2026-12-11T17:00:00Z",
        "last_timestamp": "2026-12-11T17:00:05Z",
    }


def test_session_metadata_and_workspace(tmp_path: Path) -> None:
    conversation(tmp_path, SID, STEPS)
    fake = tmp_path / "agy"
    fake.write_text("#!/bin/sh\necho 1.5.22\n")
    fake.chmod(0o755)
    agy = Agy(tmp_path, agy=str(fake))
    [session] = agy.discover()
    # No metadata entry: no title, and no workspace.
    assert agy.session_metadata(session) == {"harness_version": "1.5.22"}
    brain = str(tmp_path / "brain" / SID)
    assert agy.workspace(SID) is None
    assert agy.sync_workspace(SID, None) == brain
    assert agy.sync_workspace(SID, "/srv/work") == "/srv/work"
    # The placeholder is not a workspace.
    assert agy.sync_workspace(SID, brain) == brain
    assert agy.no_workspace(brain) and not agy.no_workspace("/srv/work")
    metadata(
        tmp_path,
        {
            SID: {
                "summary": {
                    "Title": "Run Shell Command",
                    "WorkspaceURIs": ["http://x/y", "file:///home/u/my%20project"],
                },
                "is_internal": False,
            }
        },
    )
    assert agy.session_metadata(session)["title"] == "Run Shell Command"
    assert agy.workspace(SID) == "/home/u/my project"
    assert agy.first_cwd(session) == "/home/u/my project"
    assert agy.sync_workspace(SID, "/srv/work") == "/home/u/my project"


def test_agy_fork_gives_forked_from(tmp_path: Path) -> None:
    """A conversation that agy's `/fork` made has a `parent_references` row
    that names the source; a rewind adds a row that names the conversation
    itself (R-13)."""
    conversation(tmp_path, SID, STEPS)
    db = tmp_path / "conversations" / f"{SID}.db"
    db.unlink()
    make_db(db, SID, "/w")
    agy = Agy(tmp_path, agy="hyperspace-test-no-agy")
    [session] = agy.discover()
    assert "links" not in agy.session_metadata(session)

    def reference(idx: int, source: str) -> None:
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO parent_references VALUES (?, ?)",
            (idx, ld(1, b"trajectory") + b"\x10\x01" + ld(6, source.encode())),
        )
        conn.commit()
        conn.close()

    # A rewind only.
    reference(0, SID)
    assert agy.forked_from(SID) is None
    assert "links" not in agy.session_metadata(session)
    # A fork, then a rewind in the fork.
    reference(1, SUB)
    reference(2, SID)
    assert agy.session_metadata(session)["links"] == {"forked_from": SUB}


def test_trust(tmp_path: Path) -> None:
    agy = Agy(tmp_path)
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    assert not agy.trusts(str(work))
    (tmp_path / "settings.json").write_text(
        json.dumps({"trustedWorkspaces": [str(work)]})
    )
    assert agy.trusts(str(work))
    assert agy.trusts(str(work) + "/")
    # agy compares the exact path.
    assert not agy.trusts(str(work / "sub"))


def test_tail(tmp_path: Path) -> None:
    data = b"".join(json.dumps(s).encode() + b"\n" for s in STEPS)
    assert Agy.prompts(data) == 2
    assert Agy.format_tail(data, 1) == (
        "> user (2026-12-11T17:00:04Z)\nsecond question\n\nsecond answer"
    )
    assert Agy.format_tail(data[5:], 5).splitlines()[-1] == "second answer"
    assert "first question" in Agy.format_tail(data, 2)
    assert "Command output" not in Agy.format_tail(data, 2)


def test_parse_locks() -> None:
    text = (
        "1: POSIX  ADVISORY  WRITE 991028 00:26:31745343 1073741826 1073742335\n"
        "3: FLOCK  ADVISORY  READ 798995 00:26:436995 0 EOF\n"
        "34: FLOCK  ADVISORY  WRITE 280489 00:26:35226332 0 EOF\n"
        "34: -> FLOCK  ADVISORY  WRITE 280500 00:26:35226332 0 EOF\n"
        "35: FLOCK  ADVISORY  WRITE 280490 fd:01:35226332 0 EOF\n"
        "garbage\n"
    )
    assert parse_locks(text) == {436995: {798995}, 35226332: {280489, 280490}}


def test_availability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    locks = tmp_path / "locks"
    assert unavailable("agy", "tmux", locks) == "agy and tmux not on the PATH"
    for name in ("agy", "tmux"):
        (bin_dir / name).write_text("#!/bin/sh\n")
        (bin_dir / name).chmod(0o755)
    assert unavailable("agy", "tmux", locks) == f"no {locks}"
    locks.write_text("")
    assert unavailable("agy", "tmux", locks) is None


def test_tmux_config(tmp_path: Path) -> None:
    own, state = tmp_path / "config", tmp_path / "state"
    path = tmux_config(own, state)
    assert path == state / "tmux.conf" and path.read_text() == TMUX_CONF
    own.mkdir()
    (own / "tmux.conf").write_text("set -g status on\n")
    assert tmux_config(own, state) == own / "tmux.conf"


def test_agy_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert check_agy_args(["--model=x", "--mode", "auto"]) == [
        "--model=x",
        "--mode",
        "auto",
    ]
    for bad in (["--conversation=x"], ["-i"], ["--"], [""], "x", ["-p"]):
        with pytest.raises(ConfigError):
            check_agy_args(bad)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("HYPERSPACE_AGY", raising=False)
    monkeypatch.setenv("HYPERSPACE_LAUNCHER_AGY_ARGS", '["--model", "m"]')
    (tmp_path / "hyperspace").mkdir()
    toml = tmp_path / "hyperspace" / "config.toml"
    toml.write_text('harnesses = ["claude-code"]\n')
    cfg = load()
    agy = cfg.harness_settings(registry.get("agy"))
    assert (agy["bin"], agy["args"], cfg.harnesses) == (
        "agy",
        ["--model", "m"],
        ["claude-code"],
    )
    toml.write_text('harnesses = ["codex"]\n')
    with pytest.raises(ConfigError):
        load()


def test_current_session_in_agy(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli.current_harness() == "claude-code"
    assert cli._current() is None  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", SID)
    assert cli.current_harness() == "agy"
    assert cli._current() == SID  # pyright: ignore[reportPrivateUsage]
    # In Claude Code, its variable comes first.
    claude = "0fa821d0-1760-4535-8208-4e996bc871d1"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", claude)
    assert cli.current_harness() == "claude-code"
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "../x")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    with pytest.raises(cli.Exit):
        cli._current()  # pyright: ignore[reportPrivateUsage]
    assert os.environ["ANTIGRAVITY_CONVERSATION_ID"] == "../x"


def test_files_of_a_conversation(tmp_path: Path) -> None:
    data = tmp_path / "data"
    conversation(data, SID, STEPS, db=False)
    make_db(data / "conversations" / f"{SID}.db", SID, "/w")
    brain = data / "brain" / SID
    side = {
        ".system_generated/steps/2/output.txt": "ok",
        ".system_generated/steps/x/output.txt": "not a step",
        ".system_generated/messages/a b.json": "{}",
        ".system_generated/subagents/" + SUB + ".json": "{}",
        ".system_generated/tasks/task-1.log": "",
        ".user_uploaded/pic.png": "png",
        "scratch/clone.txt": "not backed up",
        ".system_generated/logs/transcript.jsonl": "a copy",
        ".system_generated/logs/chunks/transcript_full/00000000.jsonl": "a copy",
    }
    for rel, text in side.items():
        (brain / rel).parent.mkdir(parents=True, exist_ok=True)
        (brain / rel).write_text(text)
    agy = Agy(data, state_dir=tmp_path / "state")
    [session] = agy.discover()
    files = agy.files(session, {})
    assert [(f.rel_path, f.kind) for f in files] == [
        (LOG, "log"),
        ("db.jsonl", "log"),
        ("brain/.system_generated/steps/2/output.txt", "blob"),
        ("brain/.system_generated/messages/a%20b.json", "blob"),
        (f"brain/.system_generated/subagents/{SUB}.json", "blob"),
        ("brain/.system_generated/tasks/task-1.log", "blob"),
        ("brain/.user_uploaded/pic.png", "blob"),
    ]
    rows = files[1].path
    assert rows.is_relative_to(tmp_path / "state")
    size = rows.stat().st_size
    stamp = agy.change_stamp(SID)
    assert agy.files(session, {})[1].path.stat().st_size == size
    add_step(data / "conversations" / f"{SID}.db", SID, 7)
    assert agy.change_stamp(SID) != stamp
    agy.files(session, {})
    assert rows.stat().st_size > size


def test_is_running(tmp_path: Path) -> None:
    (tmp_path / "presence").mkdir()
    lock = tmp_path / "presence" / f"{SID}.lock"
    lock.touch()
    locks = tmp_path / "locks"
    locks.write_text(
        f"1: FLOCK  ADVISORY  WRITE 4242 00:26:{lock.stat().st_ino} 0 EOF\n"
    )
    agy = Agy(tmp_path, locks=locks)
    assert agy.holders() == {4242: {SID}}
    assert agy.is_running(SID)
    assert not agy.is_running(SUB)


OTHER = "8d1f6c3e-2b0a-4c55-9e7d-1f2a3b4c5d6e"


@dataclass
class FakeTmux(Tmux):
    """The sessions of a tmux server, with no tmux."""

    by_name: dict[str, Pane] = field(default_factory=dict[str, Pane])
    killed: list[str] = field(default_factory=list[str])

    def panes(self) -> dict[str, Pane]:
        return dict(self.by_name)

    def rename(self, old: str, new: str) -> bool:
        self.by_name[new] = self.by_name.pop(old)
        return True

    def kill(self, name: str) -> None:
        self.killed.append(name)
        self.by_name.pop(name)


def settle_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holds: dict[int, list[str]]
) -> tuple[AgyDriver, FakeTmux, list[str]]:
    """A driver whose pids hold the presence locks of `holds`, with a fake
    tmux. It records the syncs."""
    data = tmp_path / "agy"
    (data / "presence").mkdir(parents=True)
    lines: list[str] = []
    for pid, sids in holds.items():
        for sid in sids:
            path = data / "presence" / f"{sid}.lock"
            path.touch()
            n = len(lines) + 1
            ino = path.stat().st_ino
            lines.append(f"{n}: FLOCK  ADVISORY  WRITE {pid} 00:26:{ino} 0 EOF")
    locks = tmp_path / "locks"
    locks.write_text("\n".join(lines) + "\n")
    adapter = Agy(data, agy="agy", locks=locks)
    state = State(tmp_path / "state")
    ctx = Context(None, state, adapter, "laptop")  # type: ignore[arg-type]
    tmux = FakeTmux(tmp_path / "tmux.conf")
    driver = AgyDriver(ctx, adapter, tmux, 60, wall=lambda: 1000.0)
    synced: list[str] = []
    monkeypatch.setattr(driver, "_sync_new", synced.append)
    return driver, tmux, synced


def pane(pid: int, path: Path, attached: bool = False) -> Pane:
    return Pane(pid, 0.0, attached, str(path))


def test_settle_keeps_the_name_of_the_open_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A launch or a resume can hold a conversation with no log yet.
    driver, tmux, synced = settle_driver(tmp_path, monkeypatch, {10: [SID]})
    tmux.by_name = {f"agy-{SID}": pane(10, tmp_path)}
    driver.settle_all(0.0)
    assert list(tmux.by_name) == [f"agy-{SID}"]
    assert synced == [] and tmux.killed == []


def test_settle_names_the_session_after_clear_and_a_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, tmux, synced = settle_driver(tmp_path, monkeypatch, {10: [OTHER]})
    conversation(tmp_path / "agy", OTHER, [prompt(0, "hello")])
    tmux.by_name = {f"agy-{SID}": pane(10, tmp_path)}
    driver.settle_all(0.0)
    assert list(tmux.by_name) == [f"agy-{OTHER}"]
    assert synced == [OTHER]
    assert driver.ctx.state.session("agy", OTHER).workspace == str(tmp_path)


def test_settle_keeps_the_name_if_the_target_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, tmux, synced = settle_driver(tmp_path, monkeypatch, {10: [OTHER]})
    conversation(tmp_path / "agy", OTHER, [prompt(0, "hello")])
    tmux.by_name = {
        f"agy-{SID}": pane(10, tmp_path),
        f"agy-{OTHER}": pane(11, tmp_path),
    }
    driver.settle_all(0.0)
    assert set(tmux.by_name) == {f"agy-{SID}", f"agy-{OTHER}"}
    assert tmux.by_name[f"agy-{SID}"].pid == 10
    assert synced == [OTHER]


def test_settle_keeps_a_session_whose_pane_holds_no_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # agy starts or exits, or the pane is not agy.
    driver, tmux, _ = settle_driver(tmp_path, monkeypatch, {})
    tmux.by_name = {f"agy-{SID}": pane(10, tmp_path)}
    driver.settle_all(0.0)
    assert list(tmux.by_name) == [f"agy-{SID}"] and tmux.killed == []


@pytest.mark.parametrize("attached", [True, False])
def test_settle_after_clear_with_no_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: bool
) -> None:
    driver, tmux, synced = settle_driver(tmp_path, monkeypatch, {10: [OTHER]})
    tmux.by_name = {f"agy-{SID}": pane(10, tmp_path, attached)}
    found = tmux.panes()
    settled = driver._settle(f"agy-{SID}", found[f"agy-{SID}"], 0.0, set(found))  # pyright: ignore[reportPrivateUsage]
    # The name of the old conversation is free for a resume.
    assert f"agy-{SID}" not in tmux.by_name
    assert synced == []
    if attached:
        assert settled == Settled()
        [name] = tmux.by_name
        assert name.startswith(NEW_PREFIX) and len(name) == len(NEW_PREFIX) + 8
    else:
        assert settled == Settled(stopped=True)
        assert tmux.by_name == {}
        assert tmux.killed[0].startswith(NEW_PREFIX)


def test_settle_after_clear_keeps_a_young_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, tmux, _ = settle_driver(tmp_path, monkeypatch, {10: [OTHER]})
    tmux.by_name = {f"agy-{SID}": Pane(10, 900.0, False, str(tmp_path))}
    driver.settle_all(600.0)
    [name] = tmux.by_name
    assert name.startswith(NEW_PREFIX) and tmux.killed == []


def test_settle_leaves_the_sessions_of_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, tmux, _ = settle_driver(tmp_path, monkeypatch, {10: [OTHER]})
    conversation(tmp_path / "agy", OTHER, [prompt(0, "hello")])
    tmux.by_name = {"launch-abc": pane(10, tmp_path), "other": pane(11, tmp_path)}
    driver.settle_all(0.0)
    assert set(tmux.by_name) == {"launch-abc", "other"}


def summaries(data: Path, rows: list[tuple[str, str]]) -> None:
    """agy's index, with the parent of each conversation."""
    index = sqlite3.connect(data / "conversation_summaries.db")
    index.execute(
        "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY,"
        " title text, workspace_uris text, parent_conversation_id text)"
    )
    index.executemany(
        "INSERT INTO conversation_summaries VALUES (?, '', '[]', ?)", rows
    )
    index.commit()
    index.close()


def test_index_and_local_children(tmp_path: Path) -> None:
    log = conversation(tmp_path, SID, STEPS)
    sub = conversation(tmp_path, SUB, STEPS)
    gone = "f1ab4b11-2868-4837-96a7-0aad23e09f95"
    conversation(tmp_path, gone, STEPS, db=False)
    summaries(tmp_path, [(SID, ""), (SUB, SID), (gone, SID)])
    agy = Agy(tmp_path)
    assert agy.transcript_index() == {SID: [log], SUB: [sub]}
    # A child with no database is not a resumable copy.
    assert agy.local_children(SID) == [SUB]
    assert agy.local_children(SUB) == []


def test_move_aside(tmp_path: Path) -> None:
    data = tmp_path / "data"
    log = conversation(data, SID, STEPS)
    db = data / "conversations" / f"{SID}.db"
    make_db(db, SID, "/w")
    out = data / "brain" / SID / ".system_generated" / "steps" / "1" / "output.txt"
    out.parent.mkdir(parents=True)
    out.write_text("tool output")
    # No process holds a lock. The file works also on a host with no
    # /proc/locks.
    locks = tmp_path / "locks"
    locks.write_text("")
    agy = Agy(data, state_dir=tmp_path / "state", locks=locks)
    session = agy.discover()[0]
    agy.files(session, {})
    # A read leaves a WAL and its index (R-10).
    assert Path(f"{db}-wal").exists()
    state = State(tmp_path / "state")
    for path in (log, agy.rows_path(SID), out):
        state.save_cursor(Cursor(str(path), "agy", SID, "x", "g", 0, 0, 0, server="s"))
    moved = agy.move_aside(log, state)
    olds = [old for old, _ in moved]
    assert olds[0] == agy.brain_dir(SID)
    assert sorted(map(str, olds)) == sorted(
        map(
            str,
            [
                db,
                Path(f"{db}-wal"),
                Path(f"{db}-shm"),
                agy.brain_dir(SID),
                agy.rows_path(SID).parent,
            ],
        )
    )
    stamps = {new.name.rsplit(SURRENDERED, 1)[1] for _, new in moved}
    assert len(stamps) == 1
    assert all(not old.exists() and new.exists() for old, new in moved)
    for path in (log, agy.rows_path(SID), out):
        assert state.cursor(path, "s") is None
    assert agy.discover() == []
    assert agy.transcript_index() == {}
    assert not agy.has_conversation(SID)
    state.close()


def test_move_aside_undoes_a_partial_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = conversation(tmp_path, SID, STEPS)
    agy = Agy(tmp_path, state_dir=tmp_path / "state")
    rename = os.rename

    def fail_on_brain(src: Path, dst: Path) -> None:
        if Path(src) == agy.brain_dir(SID):
            raise OSError("no")
        rename(src, dst)

    monkeypatch.setattr(os, "rename", fail_on_brain)
    state = State(tmp_path / "state")
    with pytest.raises(OSError, match="no"):
        agy.move_aside(log, state)
    assert agy.has_conversation(SID)
    assert log.exists()
    assert not list(tmp_path.glob(f"**/*{SURRENDERED}*"))
    state.close()


@pytest.mark.parametrize(
    ("server", "local", "want"),
    [
        ("agy", False, "agy"),
        ("claude-code", False, "claude-code"),
        # The server does not have the session: the harness with a local copy.
        ("claude-code", True, "agy"),
    ],
)
def test_teleport_picks_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, local: bool, want: str
) -> None:
    data = tmp_path / "data"
    if local:
        conversation(data, SID, STEPS)
    monkeypatch.setenv(DATA_ENV, str(data))
    monkeypatch.setattr(cli, "harness_of", lambda api, sid: server)
    sent: list[tuple[str, str]] = []

    def send(ctx: Context, adapter: Any, sid: str, to: str | None) -> str:
        assert ctx.adapter is adapter
        sent.append((adapter.harness, sid))
        return "ok"

    monkeypatch.setattr(cli, "send", send)
    ctx = Context(
        cast(Api, None), cast(State, None), ClaudeCode(tmp_path / "claude"), "h"
    )
    monkeypatch.setattr(cli, "_with_context", lambda cfg, fn: fn(ctx, ctx.adapter))
    cfg = Config(state_dir=tmp_path / "state")
    assert cli.cmd_teleport(argparse.Namespace(session=SID, to=None), cfg) == 0
    assert sent == [(want, SID)]
