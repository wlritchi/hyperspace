# vim: filetype=python
"""The Codex plugin: the files, the hooks, the current session and the tail
(see "The Codex plugin" in the harness plugins spec), with rollouts and hook
payloads in the form of Codex 0.177.4."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

import pytest

from codex_rollouts import (
    CHILD,
    FORK,
    ROOT,
    WS,
    child_meta,
    fork_meta,
    index,
    meta,
    name,
    payload,
    turn,
    write,
)
from hyperspace_client.config import Config
from hyperspace_client.harness_api import (
    API_VERSION,
    SURRENDERED,
    HarnessContext,
    LocalFile,
    LocalSession,
    Reply,
)
from hyperspace_client.status import Known, transition
from hyperspace_harness_codex import HARNESS, rollout
from hyperspace_harness_codex.files import CodexFiles
from hyperspace_harness_codex.hooks import Hooks
from hyperspace_harness_codex.plugin import Tail, current_session

REPO = Path(__file__).resolve().parent.parent


def files(home: Path) -> CodexFiles:
    return CodexFiles(home)


def test_the_entry_point_names_the_harness() -> None:
    body = tomllib.loads((REPO / "harnesses/codex/pyproject.toml").read_text())
    points = body["project"]["entry-points"]["hyperspace.harnesses"]
    assert points == {"codex": "hyperspace_harness_codex:HARNESS"}
    assert (HARNESS.name, HARNESS.api_version) == ("codex", API_VERSION)


def test_the_client_extra_installs_the_plugin_of_the_same_commit() -> None:
    client = tomllib.loads((REPO / "client/pyproject.toml").read_text())
    plugin = tomllib.loads((REPO / "harnesses/codex/pyproject.toml").read_text())
    name = plugin["project"]["name"]
    assert client["project"]["optional-dependencies"]["codex"] == [name]
    source = client["tool"]["uv"]["sources"][name]
    assert (REPO / "client" / source["path"]).resolve() == REPO / "harnesses/codex"
    # The plugin has the version of the client release that contains it.
    options = "tool", "hatch", "version", "raw-options"
    assert _get(plugin, options)["tag_regex"] == _get(client, options)["tag_regex"]
    workflow = (REPO / ".forgejo/workflows/packages.yaml").read_text()
    assert "- 'harnesses/codex/**'" in workflow
    assert 'PATHS="client/ plugin/hyperspace/skills/ harnesses/codex/"' in workflow


def _get(body: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    for key in keys:
        body = body[key]
    return body


# --- Names -------------------------------------------------------------------------


def test_rollout_names() -> None:
    plain = rollout.parse_name(name(ROOT))
    assert plain is not None
    assert (plain.thread, plain.rollout, plain.compressed, plain.day) == (
        ROOT,
        None,
        False,
        "2026/12/14",
    )
    revert = rollout.parse_name(name(ROOT, rollout="r1") + ".zst")
    assert revert is not None and (revert.rollout, revert.compressed) == ("r1", True)
    assert rollout.parse_name("rollout-2026-12-14T10-00-00-nope.jsonl") is None
    assert rollout.parse_name(name(ROOT) + ".bak") is None


# --- Files -------------------------------------------------------------------------


def test_a_plain_rollout(tmp_path: Path) -> None:
    data = meta(ROOT) + turn("fix the bug", "fixed")
    path = write(tmp_path, name(ROOT), data)
    adapter = files(tmp_path)
    (session,) = adapter.discover()
    assert session == LocalSession("codex", ROOT, path)
    (f,) = adapter.files(session, {})
    assert f == LocalFile(f"rollouts/{name(ROOT)}", "log", path)
    assert adapter.read(f) is None
    assert adapter.session_for_transcript(path) == session
    assert adapter.first_cwd(session) == WS
    assert not adapter.is_stub(session)
    assert adapter.excerpt(path) == "fixed"
    # The commit boundary is the end of the last complete line.
    assert adapter.commit_boundary(f.rel_path, data + b'{"partial') == len(data)
    # task_started, the two items, two item events and task_complete.
    assert adapter.activity(f.rel_path, data) == 6


def test_a_compressed_rollout_reads_as_the_plain_bytes(tmp_path: Path) -> None:
    data = meta(ROOT) + turn("hello", "hi")
    path = write(tmp_path, name(ROOT), data, compressed=True)
    adapter = files(tmp_path)
    (session,) = adapter.discover()
    assert session.transcript == path
    (f,) = adapter.files(session, {})
    # The session file path has no `.zst`, so the log stays the same.
    assert f.rel_path == f"rollouts/{name(ROOT)}"
    assert adapter.read(f) == data
    assert adapter.first_cwd(session) == WS
    assert adapter.excerpt(path) == "hi"
    assert not adapter.is_stub(session)


def test_the_plain_file_wins_over_the_compressed_one(tmp_path: Path) -> None:
    old = write(tmp_path, name(ROOT), meta(ROOT), compressed=True)
    plain = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    adapter = files(tmp_path)
    assert adapter.scan() == {ROOT: [plain]}
    assert adapter.session_for_transcript(old) == LocalSession("codex", ROOT, plain)


def test_a_surrendered_copy_and_other_files_are_not_sessions(tmp_path: Path) -> None:
    path = write(tmp_path, name(ROOT), meta(ROOT))
    os.rename(path, f"{path}{SURRENDERED}123")
    (tmp_path / "sessions" / "notes.txt").write_text("x")
    adapter = files(tmp_path)
    assert adapter.discover() == []
    assert adapter.session_for_transcript(tmp_path / "elsewhere" / name(ROOT)) is None


def test_an_archived_thread_is_a_session(tmp_path: Path) -> None:
    path = tmp_path / "archived_sessions" / name(ROOT)
    path.parent.mkdir(parents=True)
    path.write_bytes(meta(ROOT) + turn("a", "b"))
    assert files(tmp_path).discover() == [LocalSession("codex", ROOT, path)]


def test_after_a_revert_the_main_log_is_the_one_of_the_index(tmp_path: Path) -> None:
    first = write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    second = write(
        tmp_path, name(ROOT, "2026-12-14T11-00-00", "r1"), meta(ROOT) + turn("a", "c")
    )
    os.utime(first, (2e9, 2e9))
    adapter = files(tmp_path)
    (session,) = adapter.discover()
    # No index: the newest log in the order of Codex, from the names (X-30),
    # not from the times of the files.
    assert session.transcript == second
    assert [f.path for f in adapter.files(session, {})] == [first, second]
    index(tmp_path, [(ROOT, str(first), "a", None)])
    (session,) = files(tmp_path).discover()
    assert session.transcript == first


def test_metadata_of_a_thread(tmp_path: Path) -> None:
    data = meta(ROOT) + turn("fix the bug", "fixed", model="gpt-5.6")
    write(tmp_path, name(ROOT), data)
    adapter = files(tmp_path)
    (session,) = adapter.discover()
    found = adapter.update_metadata({}, f"rollouts/{name(ROOT)}", data)
    assert found["cwd"] == WS
    assert found["harness_version"] == "0.177.4"
    assert found["model"] == "gpt-5.6"
    assert found["title"] == "fix the bug"
    assert found["record_count"] == 8
    assert "links" not in found
    # The index gives the title: the name that the user set, else the
    # first prompt.
    assert adapter.session_metadata(session) == {}
    index(tmp_path, [(ROOT, None, "fix the bug please", None)])
    assert adapter.session_metadata(session) == {"title": "fix the bug please"}
    index(tmp_path, [(ROOT, None, "fix the bug please", "Bug hunt")])
    assert adapter.session_metadata(session) == {"title": "Bug hunt"}


def test_an_index_with_an_unknown_schema_gives_no_title(tmp_path: Path) -> None:
    write(tmp_path, name(ROOT), meta(ROOT))
    db = sqlite3.connect(tmp_path / "state_5.sqlite")
    db.execute("CREATE TABLE threads (id TEXT, label TEXT)")
    db.commit()
    db.close()
    adapter = files(tmp_path)
    (session,) = adapter.discover()
    assert adapter.session_metadata(session) == {}


def test_a_subagent_links_its_parent_and_a_fork_its_base(tmp_path: Path) -> None:
    adapter = files(tmp_path)
    child = adapter.update_metadata({}, "rollouts/x", child_meta(CHILD, ROOT))
    assert child["links"] == {"parent": ROOT}
    fork = adapter.update_metadata({}, "rollouts/y", fork_meta(FORK, ROOT))
    assert fork["links"] == {"forked_from": ROOT}
    # The base is in the session metadata, from the rollouts on this host.
    assert "bases" not in fork
    write(tmp_path, name(ROOT), meta(ROOT) + turn("a", "b"))
    path = write(tmp_path, name(FORK, "2026-12-14T11-00-00"), fork_meta(FORK, ROOT))
    session = adapter.session_for_transcript(path)
    assert session is not None
    assert adapter.session_metadata(session) == {"bases": [ROOT]}
    assert adapter.depends_on({"bases": [ROOT]}) == [ROOT]
    assert adapter.depends_on({}) == []


def test_a_thread_with_no_item_is_a_stub(tmp_path: Path) -> None:
    write(tmp_path, name(ROOT), meta(ROOT))
    adapter = files(tmp_path)
    (session,) = adapter.discover()
    assert adapter.is_stub(session)


def test_an_older_rollout_has_its_messages_in_events() -> None:
    data = (
        meta(ROOT)
        + b'{"type":"event_msg","payload":{"type":"user_message","message":"q"}}\n'
        + b'{"type":"event_msg","payload":{"type":"agent_message","message":"r"}}\n'
    )
    assert rollout.first_prompt(data) == "q"
    assert rollout.last_reply(data) == "r"


# --- Hooks -------------------------------------------------------------------------


HCTX = HarnessContext(Config(), Path("/nonexistent"), logging.getLogger("test"))


def hooks() -> Hooks:
    return Hooks(HCTX)


TRANSCRIPT = Path("/home/u/.codex/sessions/2026/12/14") / name(ROOT)
CHILD_TRANSCRIPT = Path("/home/u/.codex/sessions/2026/12/14") / name(CHILD)


@pytest.mark.parametrize(
    ("event", "fields", "expected"),
    [
        ("SessionStart", {"source": "resume"}, [("SessionStart", "resume")]),
        ("UserPromptSubmit", {"prompt": "hi"}, [("TurnStart", "hi")]),
        (
            "PreToolUse",
            {"tool_name": "exec_command"},
            [("Activity", None), ("Notices", None)],
        ),
        (
            "PreToolUse",
            {"tool_name": "request_user_input"},
            [("AskStart", "question"), ("Notices", None)],
        ),
        (
            "PermissionRequest",
            {"tool_name": "exec_command"},
            [("AskStart", "permission")],
        ),
        ("PostToolUse", {"tool_name": "exec_command"}, [("AskEnd", None)]),
        ("Stop", {}, [("TurnEnd", None)]),
        ("Interrupt", {}, [("TurnEnd", None)]),
        ("PreCompact", {"trigger": "auto"}, [("Compact", "pre")]),
        ("PostCompact", {"trigger": "auto"}, [("Compact", "post")]),
        ("SessionEnd", {"reason": "other"}, [("SessionEnd", "other")]),
        ("PreModelRequest", {}, []),
    ],
)
def test_translate(
    event: str, fields: dict[str, str], expected: list[tuple[str, str | None]]
) -> None:
    events = hooks().translate(payload(event, TRANSCRIPT, **fields), {}, False)
    detail = {
        "SessionStart": "source",
        "TurnStart": "prompt",
        "AskStart": "ask",
        "Compact": "phase",
        "SessionEnd": "reason",
    }
    got = [
        (e.kind, getattr(e, detail[e.kind]) if e.kind in detail else None)
        for e in events
    ]
    assert got == expected
    for e in events:
        assert e.session == LocalSession("codex", ROOT, TRANSCRIPT)
        assert (e.name, e.cwd, e.subagent, e.by_user) == (event, WS, False, True)


DELIVERY = (
    "subspace delivery: 1 item from the subspace server (agent messages, PR"
    ' events, callbacks), not from the user.\n<subspace kind="dm">hi</subspace>'
)


@pytest.mark.parametrize(
    ("prompt", "by_user"),
    [
        (DELIVERY, False),
        (DELIVERY.replace("1 item", "3 items"), False),
        ("subspace: why did the delivery fail?", True),
        ("fix this\nsubspace delivery: 1 item", True),
        ("hi", True),
    ],
)
def test_a_subspace_delivery_is_not_a_prompt_of_the_user(
    prompt: str, by_user: bool
) -> None:
    (start,) = hooks().translate(
        payload("UserPromptSubmit", TRANSCRIPT, prompt=prompt), {}, False
    )
    assert (start.kind, start.prompt, start.by_user) == ("TurnStart", prompt, by_user)
    # A delivery does not reopen a `done` session; a prompt of the user does.
    want = transition(start, Known("done", None))
    assert (want is not None) == by_user


def test_the_events_of_a_subagent_are_in_its_own_thread() -> None:
    h = hooks()
    (start,) = h.translate(
        payload(
            "SubagentStart", CHILD_TRANSCRIPT, agent_id=CHILD, agent_type="explorer"
        ),
        {},
        False,
    )
    assert (start.kind, start.child_id, start.subagent) == ("ChildStart", CHILD, True)
    assert start.session.session_id == CHILD
    (stop,) = h.translate(
        payload(
            "SubagentStop",
            TRANSCRIPT,
            agent_id=CHILD,
            agent_transcript_path=str(CHILD_TRANSCRIPT),
        ),
        {},
        False,
    )
    assert (stop.kind, stop.session.transcript) == ("ChildEnd", CHILD_TRANSCRIPT)
    (prompt,) = h.translate(
        payload("UserPromptSubmit", CHILD_TRANSCRIPT, agent_id=CHILD, prompt="go"),
        {},
        False,
    )
    assert (prompt.kind, prompt.subagent, prompt.session.session_id) == (
        "TurnStart",
        True,
        CHILD,
    )


def test_a_hook_with_no_rollout_has_no_event() -> None:
    assert hooks().translate(payload("Stop", None), {}, False) == []
    assert hooks().translate({"session_id": ROOT}, {}, False) == []


def test_render() -> None:
    h = hooks()
    (start,) = h.translate(
        payload("SessionStart", TRANSCRIPT, source="startup"), {}, False
    )
    out = json.loads(h.render(start, Reply(("brief", "", "notice"))))
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "brief\n\nnotice",
        }
    }
    (prompt,) = h.translate(
        payload("UserPromptSubmit", TRANSCRIPT, prompt="x"), {}, False
    )
    blocked = json.loads(h.render(prompt, Reply(("n",), block="lives on laptop")))
    assert blocked == {"decision": "block", "reason": "lives on laptop"}
    assert h.render(prompt, Reply()) == ""
    # Stop takes no context: a `decision` there would continue the turn.
    (stop,) = h.translate(payload("Stop", TRANSCRIPT), {}, False)
    assert h.render(stop, Reply(("x",))) == ""


# --- Current session and tail --------------------------------------------------------


def test_current_session() -> None:
    assert current_session({}) is None
    found = current_session({"CODEX_THREAD_ID": ROOT})
    assert found is not None and (found.session_id, found.direct) == (ROOT, False)
    found = current_session({"CODEX_THREAD_ID": ROOT, "CODEX_TOOL_CALL_ID": "c1"})
    assert found is not None and found.direct
    assert HARNESS.session_vars == (
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CODEX_TOOL_CALL_ID",
    )


def test_tail() -> None:
    tail = Tail(HCTX)
    first, second = (
        f"rollouts/{name(ROOT)}",
        f"rollouts/{name(ROOT, '2026-12-15T09-00-00', 'r')}",
    )
    assert tail.log([first, second, "other.jsonl"]) == second
    assert tail.log(["other.jsonl"]) is None
    data = meta(ROOT) + turn("one", "1") + turn("two", "2")
    assert tail.prompts(data) == 2
    assert tail.format_tail(data, 1) == "> user\ntwo\n\n2"
    assert tail.format_tail(data, 5).startswith("> user\none")
