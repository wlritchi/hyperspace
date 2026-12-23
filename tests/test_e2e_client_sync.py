# vim: filetype=python
"""The client sync engine against an in-process server."""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from _hs import (
    FakeClaude,
    Server,
    context,
    make_server,
    prompt,
    text_reply,
    tool_call,
    tool_result,
)
from hyperspace_client.api import Api, ApiError
from hyperspace_client.builtin.claude_code.adapter import sanitize_path
from hyperspace_client.checkpoint import checkpoint
from hyperspace_client.cli import _sweep
from hyperspace_client.config import Config
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.state import State
from hyperspace_client.sync import (
    CHUNK,
    RECORD_MAX,
    Context,
    Source,
    Syncer,
    _chunk_size,
    _record_start,
    _records_ending,
)
from hyperspace_protocol import MAX_BODY
from store import SessionKey

WS = "/home/wlritchi/hyperspace"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(tmp_path / "server")
    yield s
    s.close()


@pytest.fixture
def fake(tmp_path: Path) -> FakeClaude:
    return FakeClaude(tmp_path / "claude")


def sync(ctx: Context, transcript: Path, workspace: str = WS) -> Any:
    session = ctx.adapter.session_for_transcript(transcript)
    assert session is not None
    return Syncer(ctx, session, workspace).run()


def log_entry(server: Server, sid: str, path: str = "transcript.jsonl") -> Any:

    manifest = server.store.manifest(SessionKey("default", "claude-code", sid))
    return next(f for f in manifest["files"] if f["path"] == path), manifest


def active_bytes(server: Server, sid: str, path: str = "transcript.jsonl") -> bytes:

    entry, _ = log_entry(server, sid, path)
    return server.store.read_log(
        SessionKey("default", "claude-code", sid), entry["active"], 0, None
    )


def test_growth_and_partial_lines(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    sid = t.stem
    fake.write(t, prompt("hello"), tool_call(), tool_result(), partial='{"type": "us')
    r = sync(ctx, t)
    full = t.read_bytes()
    boundary = full.rfind(b"\n") + 1
    assert active_bytes(server, sid) == full[:boundary]
    assert r.session["lease"]["host"] == "laptop"
    # Finish the partial line and add more.
    with open(t, "a") as f:
        f.write('er", "message": {"content": "more"}}\n')
    fake.write(t, text_reply())
    sync(ctx, t)
    assert active_bytes(server, sid) == t.read_bytes()
    entry, manifest = log_entry(server, sid)
    assert len(entry["generations"]) == 1
    # Activity: one prompt, one tool call, and the completed prompt.
    assert entry["generations"][0]["activity"] == 3
    assert manifest["metadata"]["workspace"] == WS
    assert manifest["metadata"]["cwd"] == WS


def test_nothing_to_send_is_a_no_op(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("hi"))
    sync(ctx, t)
    r = sync(ctx, t)
    assert r.uploaded == 0 and r.files == 0


def test_titles(server: Server, fake: FakeClaude, tmp_path: Path) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("hi"), {"type": "ai-title", "aiTitle": "AI title"})
    sync(ctx, t)
    _, manifest = log_entry(server, t.stem)
    assert manifest["metadata"]["title"] == "AI title"
    fake.write(
        t,
        {"type": "custom-title", "customTitle": "Mine"},
        {"type": "ai-title", "aiTitle": "Later AI title"},
    )
    sync(ctx, t)
    _, manifest = log_entry(server, t.stem)
    assert manifest["metadata"]["title"] == "Mine"


def test_tail_truncation_forks_a_rewrite(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    sync(ctx, t)
    fake.write(t, tool_call())
    sync(ctx, t)
    # Claude Code removes the last record and writes a different one.
    keep = t.read_bytes().split(b"\n")[0] + b"\n"
    with open(t, "r+b") as f:
        f.truncate(len(keep))
    fake.write(t, text_reply("instead"))
    r = sync(ctx, t)
    assert active_bytes(server, t.stem) == t.read_bytes()
    entry, manifest = log_entry(server, t.stem)
    causes = sorted(g["cause"] for g in entry["generations"])
    assert causes == ["rewrite", "root"]
    assert manifest["state"]["state"] == "normal"
    assert not r.diverged


def test_full_rewrite_with_new_inode(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    sync(ctx, t)
    fake.write(t, prompt("two"))
    sync(ctx, t)
    first = t.read_bytes().split(b"\n")[0] + b"\n"
    tmp = t.with_suffix(".tmp")
    tmp.write_bytes(first + b'{"type": "user", "message": {"content": "other"}}\n')
    os.replace(tmp, t)
    sync(ctx, t)
    assert active_bytes(server, t.stem) == t.read_bytes()
    entry, _ = log_entry(server, t.stem)
    rewrite = next(g for g in entry["generations"] if g["cause"] == "rewrite")
    assert rewrite["fork_offset"] == len(first)


def test_transcript_that_moves_back_keeps_its_branch(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    # A `/cd` moves the transcript from A to B and back to A. Each move
    # writes a new file. The old files go to `held`, so that the new files
    # cannot get their inode numbers.
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    ws_b = "/home/wlritchi/hyperspace/.claude/worktrees/other"
    a = fake.transcript(WS)
    sid = a.stem
    held = tmp_path / "held"
    held.mkdir()

    def move(old: Path, workspace: str) -> Path:
        new = fake.transcript(workspace, sid)
        new.write_bytes(old.read_bytes())
        os.rename(old, held / f"{len(list(held.iterdir()))}.jsonl")
        return new

    fake.write(a, prompt("one"), tool_call())
    sync(ctx, a)
    b = move(a, ws_b)
    fake.write(b, prompt("two"), tool_call())
    sync(ctx, b, ws_b)
    a = move(b, WS)
    fake.write(a, prompt("three"), tool_call())
    r = sync(ctx, a)
    assert not r.diverged
    entry, manifest = log_entry(server, sid)
    assert [g["cause"] for g in entry["generations"]] == ["root"]
    assert manifest["state"]["state"] == "normal"
    assert active_bytes(server, sid) == a.read_bytes()


def test_renamed_transcript_does_not_use_the_cursor_of_its_old_path(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    # A rename keeps the inode. Thus the cursor of A still matches the file
    # when it comes back, but the file has changed at B in the meantime.
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    ws_b = "/home/wlritchi/hyperspace/.claude/worktrees/other"
    a = fake.transcript(WS)
    sid = a.stem
    fake.write(a, prompt("one"), tool_call())
    sync(ctx, a)
    b = fake.transcript(ws_b, sid)
    os.rename(a, b)
    fake.write(b, prompt("two"), tool_call())
    sync(ctx, b, ws_b)
    # Claude Code removes the last record at B and writes a different one.
    data = b.read_bytes()
    with open(b, "r+b") as f:
        f.truncate(data.rstrip(b"\n").rfind(b"\n") + 1)
    fake.write(b, prompt("instead"))
    sync(ctx, b, ws_b)
    os.rename(b, a)
    fake.write(a, prompt("three"), tool_call())
    r = sync(ctx, a)
    assert not r.diverged
    entry, manifest = log_entry(server, sid)
    assert sorted(g["cause"] for g in entry["generations"]) == ["rewrite", "root"]
    assert manifest["state"]["state"] == "normal"
    assert active_bytes(server, sid) == a.read_bytes()


def test_rewrite_of_a_second_copy_with_other_bytes_conflicts(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    # Two local copies of one session. The old copy at B gets different
    # bytes, so it does not continue the active branch.
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    ws_b = "/home/wlritchi/hyperspace/.claude/worktrees/other"
    a = fake.transcript(WS)
    sid = a.stem
    fake.write(a, prompt("one"), tool_call())
    sync(ctx, a)
    b = fake.transcript(ws_b, sid)
    b.write_bytes(a.read_bytes())
    sync(ctx, b, ws_b)
    # The copy at A gets a rewrite and new work.
    keep = a.read_bytes().split(b"\n")[0] + b"\n"
    with open(a, "r+b") as f:
        f.truncate(len(keep))
    fake.write(a, prompt("work at A"), tool_call())
    sync(ctx, a)
    old = b.read_bytes()
    new = b.with_suffix(".tmp")
    new.write_bytes(old)
    fake.write(new, prompt("work at B"), tool_call())
    os.replace(new, b)
    sync(ctx, b, ws_b)
    entry, manifest = log_entry(server, sid)
    assert [g["cause"] for g in entry["generations"]] == ["root", "rewrite", "rewrite"]
    assert manifest["state"]["state"] == "conflicted"


def test_unreachable_server_then_recovery(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    down = Context(
        api=Api("http://127.0.0.1:9", "hsp_x", timeout=0.5),
        state=State(state_dir),
        adapter=fake.adapter,
        host="laptop",
    )
    with pytest.raises(httpx.HTTPError):
        sync(down, t)
    assert down.state.cursor(t, down.api.cache_identity) is None
    fake.write(t, prompt("two"))
    ctx = context(server.api("laptop"), state_dir, fake, "laptop")
    sync(ctx, t)
    assert active_bytes(server, t.stem) == t.read_bytes()


def test_lost_state_adopts_the_server_copy(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    t = fake.transcript(WS)
    fake.write(t, prompt("one"), tool_call())
    sync(context(server.api("laptop"), tmp_path / "s1", fake, "laptop"), t)
    fake.write(t, prompt("two"))
    # A new state directory: the client does not know what it sent.
    sync(context(server.api("laptop"), tmp_path / "s2", fake, "laptop"), t)
    entry, _ = log_entry(server, t.stem)
    assert len(entry["generations"]) == 1
    assert active_bytes(server, t.stem) == t.read_bytes()


def test_lost_cursor_save_is_adopted(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    sync(ctx, t)
    saved = ctx.state.cursor(t, ctx.api.cache_identity)
    assert saved is not None
    fake.write(t, prompt("two"), prompt("three"))
    sync(ctx, t)
    # The append committed, but the cursor save was lost.
    ctx.state.save_cursor(saved)
    fake.write(t, prompt("four"))
    r = sync(ctx, t)
    assert not r.diverged
    entry, _ = log_entry(server, t.stem)
    assert len(entry["generations"]) == 1
    assert active_bytes(server, t.stem) == t.read_bytes()


def test_append_retry_does_not_adopt_another_hosts_bytes(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    laptop = context(server.api("laptop"), tmp_path / "s1", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    sync(laptop, t)
    saved = laptop.state.cursor(t, laptop.api.cache_identity)
    assert saved is not None
    fake.write(t, prompt("two"))
    sync(laptop, t)
    common = t.read_bytes()
    # The append committed, but its response or cursor save was lost.
    laptop.state.save_cursor(saved)

    laptop.api.grant("claude-code", t.stem, "agent-1")
    other = FakeClaude(tmp_path / "claude2")
    t2 = other.transcript(WS, t.stem)
    t2.write_bytes(common)
    agent = context(server.api("agent"), tmp_path / "s2", other, "agent-1")
    sync(agent, t2)
    other.write(t2, prompt("agent work"))
    sync(agent, t2)

    # Retry the exact segment after another host extended the generation.
    sync(laptop, t)
    cursor = laptop.state.cursor(t, laptop.api.cache_identity)
    assert cursor is not None
    assert cursor.length == len(common)
    assert cursor.segments[-1].offset + cursor.segments[-1].length == cursor.length

    fake.write(t, prompt("E" * 1000), tool_call())
    result = sync(laptop, t)
    assert result.diverged
    entry, manifest = log_entry(server, t.stem)
    assert manifest["state"]["state"] == "conflicted"
    root = next(g for g in entry["generations"] if g["cause"] == "root")
    branch = next(g for g in entry["generations"] if g["cause"] == "diverge")
    assert branch["fork_offset"] == len(common)
    key = SessionKey("default", "claude-code", t.stem)
    assert server.store.read_log(key, root["id"], 0, None) == t2.read_bytes()
    assert server.store.read_log(key, branch["id"], 0, None) == t.read_bytes()


def test_two_hosts_diverge(server: Server, fake: FakeClaude, tmp_path: Path) -> None:
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    laptop = context(server.api("laptop"), tmp_path / "s1", fake, "laptop")
    sync(laptop, t)
    laptop.api.grant("claude-code", t.stem, "agent-1")
    # The agent has its own copy of the file, with different new content.
    other = FakeClaude(tmp_path / "claude2")
    t2 = other.transcript("/home/agent/workspace", t.stem)
    t2.write_bytes(t.read_bytes())
    agent = context(server.api("agent"), tmp_path / "s2", other, "agent-1")
    sync(agent, t2, "/home/agent/workspace")  # adopts the server copy
    other.write(t2, prompt("agent work"))
    sync(agent, t2, "/home/agent/workspace")
    fake.write(t, prompt("laptop work"))
    r = sync(laptop, t)
    assert r.diverged
    entry, manifest = log_entry(server, t.stem)
    assert sorted(g["cause"] for g in entry["generations"]) == ["diverge", "root"]
    assert manifest["state"]["state"] == "conflicted"


def _agent_ahead(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> tuple[Context, Path, Context, Path]:
    """The laptop and agent-1 have the same copy of a session. The agent
    then appends two prompts. The laptop does not have them yet."""
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    laptop = context(server.api("laptop"), tmp_path / "s1", fake, "laptop")
    sync(laptop, t)
    laptop.api.grant("claude-code", t.stem, "agent-1")
    other = FakeClaude(tmp_path / "claude2")
    t2 = other.transcript(WS, t.stem)
    t2.write_bytes(t.read_bytes())
    agent = context(server.api("agent"), tmp_path / "s2", other, "agent-1")
    sync(agent, t2)
    other.write(t2, prompt("two"), prompt("three"))
    sync(agent, t2)
    return laptop, t, agent, t2


def test_a_host_behind_with_the_same_bytes_continues_the_branch(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    laptop, t, _, t2 = _agent_ahead(server, fake, tmp_path)
    # The laptop gets the same "two" as the agent, but not "three" yet.
    fake.write(t, prompt("two"))
    r = sync(laptop, t)
    assert not r.diverged
    cursor = laptop.state.cursor(t, laptop.api.cache_identity)
    assert cursor is not None and cursor.length == len(t.read_bytes())
    fake.write(t, prompt("three"))
    assert not sync(laptop, t).diverged
    fake.write(t, prompt("four"))
    assert not sync(laptop, t).diverged
    t2.write_bytes(t.read_bytes())
    entry, manifest = log_entry(server, t.stem)
    assert [g["cause"] for g in entry["generations"]] == ["root"]
    assert manifest["state"]["state"] == "normal"
    assert active_bytes(server, t.stem) == t.read_bytes()


def test_a_host_behind_with_other_bytes_diverges(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    laptop, t, _, _ = _agent_ahead(server, fake, tmp_path)
    fake.write(t, prompt("x"))
    r = sync(laptop, t)
    assert r.diverged
    entry, _ = log_entry(server, t.stem)
    assert sorted(g["cause"] for g in entry["generations"]) == ["diverge", "root"]


def test_a_new_cursor_behind_the_server_continues_the_branch(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    _, t, _, t2 = _agent_ahead(server, fake, tmp_path)
    # A third host with no cursor has a copy that is a prefix of the server's.
    third = FakeClaude(tmp_path / "claude3")
    t3 = third.transcript(WS, t.stem)
    t3.write_bytes(t2.read_bytes()[: len(t.read_bytes())])
    host = context(server.api("laptop"), tmp_path / "s3", third, "laptop")
    assert not sync(host, t3).diverged
    cursor = host.state.cursor(t3, host.api.cache_identity)
    assert cursor is not None and cursor.length == len(t3.read_bytes())
    third.write(t3, prompt("two"), prompt("three"))
    assert not sync(host, t3).diverged
    entry, _ = log_entry(server, t.stem)
    assert [g["cause"] for g in entry["generations"]] == ["root"]
    assert active_bytes(server, t.stem) == t3.read_bytes()


def test_a_record_larger_than_a_chunk_goes_up_whole(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("x" * (CHUNK + 100)), tool_call())
    sync(ctx, t)
    assert active_bytes(server, t.stem) == t.read_bytes()
    entry, _ = log_entry(server, t.stem)
    assert entry["generations"][0]["activity"] == 2
    cursor = ctx.state.cursor(t, ctx.api.cache_identity)
    assert cursor is not None
    data = t.read_bytes()
    # Each append ends at the end of a record.
    for seg in cursor.segments:
        assert data[seg.offset + seg.length - 1 : seg.offset + seg.length] == b"\n"


def test_a_record_larger_than_a_request_keeps_its_activity(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("x" * (MAX_BODY + 100)), tool_call())
    sync(ctx, t)
    assert active_bytes(server, t.stem) == t.read_bytes()
    entry, _ = log_entry(server, t.stem)
    assert entry["generations"][0]["activity"] == 2
    _, manifest = log_entry(server, t.stem)
    assert manifest["metadata"]["cwd"] == WS


def test_two_hosts_diverge_with_large_prompts(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    laptop = context(server.api("laptop"), tmp_path / "s1", fake, "laptop")
    sync(laptop, t)
    laptop.api.grant("claude-code", t.stem, "agent-1")
    other = FakeClaude(tmp_path / "claude2")
    t2 = other.transcript("/home/agent/workspace", t.stem)
    t2.write_bytes(t.read_bytes())
    agent = context(server.api("agent"), tmp_path / "s2", other, "agent-1")
    sync(agent, t2, "/home/agent/workspace")
    other.write(t2, prompt("a" * (CHUNK + 100)))
    sync(agent, t2, "/home/agent/workspace")
    fake.write(t, prompt("l" * (CHUNK + 100)))
    r = sync(laptop, t)
    assert r.diverged
    _, manifest = log_entry(server, t.stem)
    assert manifest["state"]["state"] == "conflicted"


def test_two_hosts_diverge_in_the_last_piece_of_a_large_record(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    shared = len(t.read_bytes())
    laptop = context(server.api("laptop"), tmp_path / "s1", fake, "laptop")
    sync(laptop, t)
    laptop.api.grant("claude-code", t.stem, "agent-1")
    other = FakeClaude(tmp_path / "claude2")
    t2 = other.transcript("/home/agent/workspace", t.stem)
    t2.write_bytes(t.read_bytes())
    agent = context(server.api("agent"), tmp_path / "s2", other, "agent-1")
    sync(agent, t2, "/home/agent/workspace")
    # Each record is too large for one request. The first piece of the two
    # records is the same, and only the last piece is different.
    other.write(t2, prompt("x" * (MAX_BODY + 100) + "a"))
    sync(agent, t2, "/home/agent/workspace")
    fake.write(t, prompt("x" * (MAX_BODY + 100) + "l"))
    r = sync(laptop, t)
    assert r.diverged
    entry, manifest = log_entry(server, t.stem)
    assert manifest["state"]["state"] == "conflicted"
    by_cause = {g["cause"]: g for g in entry["generations"]}
    assert sorted(by_cause) == ["diverge", "root"]
    # The laptop skipped the same first piece, then forked inside the record.
    assert by_cause["diverge"]["fork_offset"] > shared
    key = SessionKey("default", "claude-code", t.stem)
    agent_branch = server.store.read_log(key, by_cause["root"]["id"], 0, None)
    laptop_branch = server.store.read_log(key, by_cause["diverge"]["id"], 0, None)
    assert agent_branch == t2.read_bytes()
    assert laptop_branch == t.read_bytes()
    assert by_cause["root"]["activity"] == 2
    assert by_cause["diverge"]["activity"] == 1


def test_a_retry_does_not_skip_other_bytes(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    t = fake.transcript(WS)
    fake.write(t, prompt("one"))
    laptop = context(server.api("laptop"), tmp_path / "s1", fake, "laptop")
    sync(laptop, t)
    laptop.api.grant("claude-code", t.stem, "agent-1")
    other = FakeClaude(tmp_path / "claude2")
    t2 = other.transcript("/home/agent/workspace", t.stem)
    t2.write_bytes(t.read_bytes())
    agent = context(server.api("agent"), tmp_path / "s2", other, "agent-1")
    sync(agent, t2, "/home/agent/workspace")
    # The agent uploads the same record as the laptop, then one more.
    other.write(t2, prompt("same"))
    sync(agent, t2, "/home/agent/workspace")
    other.write(t2, prompt("agent work"))
    sync(agent, t2, "/home/agent/workspace")
    # The laptop's append is a retry of the agent's segment. The cursor
    # must not move past the agent's next record, which the laptop does
    # not have.
    fake.write(t, prompt("same"))
    sync(laptop, t)
    cursor = laptop.state.cursor(t, laptop.api.cache_identity)
    assert cursor is not None
    assert cursor.length == len(t.read_bytes())
    fake.write(t, prompt("laptop work"))
    r = sync(laptop, t)
    assert r.diverged
    entry, manifest = log_entry(server, t.stem)
    assert manifest["state"]["state"] == "conflicted"
    key = SessionKey("default", "claude-code", t.stem)
    contents = sorted(
        server.store.read_log(key, g["id"], 0, None) for g in entry["generations"]
    )
    assert contents == sorted([t.read_bytes(), t2.read_bytes()])


def test_chunk_size_and_records(tmp_path: Path) -> None:
    data = b"ab\ncdef\ngh\n"
    assert _chunk_size(data, 4, 8) == 3  # the last newline in 4 bytes
    assert _chunk_size(b"abcdef\ngh\n", 4, 8) == 7  # one whole record
    assert _chunk_size(b"abcdefghij\n", 4, 8) == 4  # too large: a piece
    assert _chunk_size(b"abc", 4, 8) == 3
    assert RECORD_MAX < MAX_BODY
    path = tmp_path / "log"
    path.write_bytes(data)
    assert _record_start(Source(path), 0) == 0
    assert _record_start(Source(path), 3) == 3
    assert _record_start(Source(path), 5) == 3
    # A piece holds the records that end in it, also when an earlier piece
    # holds their start.
    assert _records_ending(Source(path), 0, 0, data[:5]) == (b"ab\n", 3)
    assert _records_ending(Source(path), 3, 5, data[5:9]) == (b"cdef\n", 8)
    # A piece without the end of a record holds no record.
    assert _records_ending(Source(path), 3, 4, data[4:6]) == (b"", 3)


def test_side_files(server: Server, fake: FakeClaude, tmp_path: Path) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, {**prompt("hi"), "slug": "my-plan"})
    side = t.with_suffix("")
    (side / "subagents").mkdir(parents=True)
    (side / "subagents" / "agent-a1.jsonl").write_text('{"type": "user"}\n')
    (side / "subagents" / "agent-a1.meta.json").write_text('{"agentType": "x"}')
    (side / "tool-results").mkdir()
    (side / "tool-results" / "toolu 01.txt").write_text("big output")
    (fake.root / "plans").mkdir()
    (fake.root / "plans" / "my-plan.md").write_text("# Plan")
    history = fake.root / "file-history" / t.stem
    history.mkdir(parents=True)
    (history / "abc123@v1").write_text("old file")
    sync(ctx, t)
    _, manifest = log_entry(server, t.stem)
    paths = {f["path"]: f["kind"] for f in manifest["files"]}
    assert paths == {
        "transcript.jsonl": "log",
        "subagents/agent-a1.jsonl": "log",
        "subagents/agent-a1.meta.json": "blob",
        "tool-results/toolu%2001.txt": "blob",
        "plans/my-plan.md": "blob",
        "file-history/abc123@v1": "blob",
    }
    # Unchanged blobs are not sent again.
    assert sync(ctx, t).uploaded == 0


def test_set_aside_files_are_not_sessions(fake: FakeClaude) -> None:
    t = fake.transcript(WS)
    t.with_name(t.name + ".hyperspace-surrendered-1").write_text("x\n")
    t.with_name(f"{t.stem}.orphaned-1-x.jsonl").write_text("x\n")
    t.with_name("agent-abc.jsonl").write_text("x\n")
    assert [s.session_id for s in fake.adapter.discover()] == [t.stem]


def test_backfill_many_sessions(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:

    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    for i in range(20):
        t = fake.transcript(f"/home/wlritchi/p{i % 4}")
        fake.write(t, prompt(f"session {i}", cwd=f"/home/wlritchi/p{i % 4}"))
    cfg = Config(
        host="laptop", exclude_cwd=["/home/wlritchi/p3"], state_dir=tmp_path / "state"
    )
    _sweep(cfg, ctx, None)
    summaries = server.store.list_sessions("default", "laptop", "all")
    assert len(summaries) == 15
    assert {s["metadata"]["workspace"] for s in summaries} == {
        "/home/wlritchi/p0",
        "/home/wlritchi/p1",
        "/home/wlritchi/p2",
    }


def test_a_sweep_stops_when_the_quota_is_used_up(
    tmp_path: Path, fake: FakeClaude
) -> None:
    server = make_server(tmp_path / "data", bytes_per_day=2000)
    try:
        ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
        refused: list[int] = []
        server.clients[-1].event_hooks["response"].append(
            lambda r: refused.append(1) if r.status_code == 429 else None
        )
        for i in range(10):
            t = fake.transcript(f"/home/wlritchi/p{i}")
            fake.write(t, prompt("x" * 500, cwd=f"/home/wlritchi/p{i}"))
        cfg = Config(host="laptop", state_dir=tmp_path / "state")
        with pytest.raises(ApiError, match="rate_limited"):
            _sweep(cfg, ctx, None)
        stored = len(server.store.list_sessions("default", "laptop", "all"))
        assert 0 < stored < 10
        # The sweep sent no more uploads after the first refusal.
        assert refused == [1]
    finally:
        server.close()


def test_a_sweep_continues_after_a_local_error_in_one_session(
    server: Server,
    fake: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    sids = sorted(str(uuid.uuid4()) for _ in range(2))
    for sid in sids:
        fake.write(fake.transcript(WS, sid), prompt(f"session {sid}"))
    # A file name that is not UTF-8 makes the first session fail locally.
    side = fake.root / "projects" / sanitize_path(WS) / sids[0] / "tool-results"
    side.mkdir(parents=True)
    (side / os.fsdecode(b"bad\xff.txt")).write_text("x")
    refreshed: list[str] = []
    monkeypatch.setattr(
        "hyperspace_client.cli.refresh_states",
        lambda _, adapter: refreshed.append(adapter.harness),
    )
    cfg = Config(host="laptop", state_dir=tmp_path / "state")
    assert _sweep(cfg, ctx, None) == 0
    stored = {
        s["session_id"] for s in server.store.list_sessions("default", "laptop", "all")
    }
    assert sids[1] in stored
    # The sweep refreshes the lease states of each adapter.
    assert refreshed == ["claude-code", "agy"]


# --- Checkpoint scheduling ----------------------------------------------------


def test_checkpoint_skips_while_another_process_syncs(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    calls: list[int] = []
    with state.try_lock("h", "s") as locked:
        assert locked
        runs = checkpoint(state, "h", "s", lambda: calls.append(1), 10, wait=False)
    assert runs == 0 and calls == []
    # The mark stays for the process that holds the lock.
    assert state.dirty_since("h", "s") is not None


def test_checkpoint_runs_again_for_marks_made_during_a_sync(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    sleeps: list[float] = []
    clock = iter(float(i) for i in range(100))
    calls = 0

    def work() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # A hook fires during the first sync; its process cannot get the
            # lock and exits.
            other = State(tmp_path / "state")
            runs = checkpoint(other, "h", "s", lambda: None, 10, wait=False)
            assert runs == 0

    runs = checkpoint(
        state, "h", "s", work, 10, sleep=sleeps.append, clock=lambda: next(clock)
    )
    assert runs == 2
    assert len(sleeps) == 1 and sleeps[0] > 0
    assert state.dirty_since("h", "s") is None


def test_many_concurrent_checkpoints_give_one_sync_at_a_time(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    State(state_dir).close()
    active = 0
    peak = 0
    total = 0
    guard = threading.Lock()

    def work() -> None:
        nonlocal active, peak, total
        with guard:
            active += 1
            peak = max(peak, active)
            total += 1
        threading.Event().wait(0.02)
        with guard:
            active -= 1

    def trigger() -> None:
        state = State(state_dir)
        checkpoint(state, "h", "s", work, 0.01)
        state.close()

    threads = [threading.Thread(target=trigger) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1
    assert 1 <= total < 20
    assert State(state_dir).dirty_since("h", "s") is None


def test_local_session_type() -> None:
    assert LocalSession("claude-code", "x", Path("/x.jsonl")).harness == "claude-code"


def test_oversized_side_files_go_up_as_logs(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("hi"))
    side = t.with_suffix("") / "tool-results"
    side.mkdir(parents=True)
    big = os.urandom(9 * 1024 * 1024)
    (side / "big.bin").write_bytes(big)
    sync(ctx, t)
    entry, _ = log_entry(server, t.stem, "tool-results/big.bin")
    assert entry["kind"] == "log"
    assert active_bytes(server, t.stem, "tool-results/big.bin") == big


def test_unchanged_files_are_not_hashed(
    server: Server, fake: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("hi"))
    sync(ctx, t)

    def fail(*args: object) -> bool:
        raise AssertionError("an unchanged file was hashed")

    monkeypatch.setattr("hyperspace_client.sync._last_segment_ok", fail)
    assert sync(ctx, t).uploaded == 0
    monkeypatch.undo()
    fake.write(t, prompt("more"))
    assert sync(ctx, t).uploaded > 0


def test_blob_growth_promotes_without_losing_history(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    t = fake.transcript(WS)
    fake.write(t, prompt("hi"))
    side = t.with_suffix("") / "tool-results" / "growing.bin"
    side.parent.mkdir(parents=True)
    side.write_bytes(b"old")
    sync(ctx, t)
    path = "tool-results/growing.bin"
    key = SessionKey("default", "claude-code", t.stem)
    big = b"x" * (9 * 1024 * 1024)
    side.write_bytes(big)
    sync(ctx, t)
    # A sync with cursors does not read the manifest for its blobs.
    server.store.flush_audit()
    reads = server.store._db.execute(
        "SELECT COUNT(*) FROM read_audit WHERE what = 'manifest'"
    ).fetchone()[0]
    assert reads == 0
    assert active_bytes(server, t.stem, path) == big
    entry, _ = log_entry(server, t.stem, path)
    assert entry["versions"][0]["size"] == 3
    assert server.store.read_blob(key, path, 1) == b"old"
    # Lost cursors must not change a promoted file back to a blob.
    ctx = context(server.api("laptop"), tmp_path / "fresh-state", fake, "laptop")
    side.write_bytes(b"small again")
    sync(ctx, t)
    assert active_bytes(server, t.stem, path) == b"small again"
    server.store.purge_blob_version(key, path, 1, "test")
    assert active_bytes(server, t.stem, path) == b"small again"
