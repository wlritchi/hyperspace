# vim: filetype=python
"""Projects on the client: the tree of the list, the project line of the
session brief, and the saved project summary."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hyperspace_client import projects
from hyperspace_client.state import State
from hyperspace_protocol import SessionStateBody, SessionSummary

H = "claude-code"
SPEC = Path(__file__).resolve().parent.parent / "docs/specs/2026-12-12-projects.md"


@pytest.fixture
def state(tmp_path: Path) -> Iterator[State]:
    s = State(tmp_path / "state")
    yield s
    s.close()


def s(sid: str, under: str | None = None, rank: int = 0) -> SessionSummary:
    body: Any = {
        "harness": H,
        "session_id": sid,
        "metadata": {"title": sid, "rank": rank},
        "state": {
            "state": "normal",
            "lease": {"state": "free", "since": "x"},
            "shown_under": None
            if under is None
            else {"harness": H, "session_id": under},
        },
    }
    return body


def key(x: SessionSummary) -> int:
    return x["metadata"]["rank"]  # type: ignore[typeddict-item]


def ids(rows: list[tuple[int, SessionSummary]]) -> list[tuple[int, str]]:
    return [(d, x["session_id"]) for d, x in rows]


def test_the_tree_puts_the_root_first_and_its_sessions_at_the_top() -> None:
    root = s("r")
    found = [
        s("b", under="r", rank=2),
        s("a", rank=1),
        s("c", under="a", rank=3),
        s("lost", under="not-listed", rank=4),
        root,
    ]
    tree = projects.build(found, root, key)
    assert ids(tree.rows()) == [(0, "r"), (0, "a"), (1, "c"), (0, "b"), (0, "lost")]
    assert ids(tree.rows(lambda sid: False)) == [
        (0, "r"),
        (0, "a"),
        (0, "b"),
        (0, "lost"),
    ]
    assert [x["session_id"] for x in tree.descendants("a")] == ["c"]
    assert tree.parent("c") == "a" and tree.parent("b") is None


def test_with_rank_each_level_is_in_the_sequence_of_the_counts_under_it() -> None:
    # Rank 0 is ready, 2 is waiting, 4 is ready:idle. "p" is ready:idle
    # with two ready sessions under it: (2, 0, 1). "w" is waiting with one
    # ready session under it: (1, 1, 0). "r" is ready with nothing under it:
    # (1, 0, 0).
    found = [
        s("r", rank=0),
        s("w", rank=2),
        s("w1", under="w", rank=0),
        s("p", rank=4),
        s("q", under="p", rank=4),
        s("q1", under="q", rank=0),
        s("p1", under="p", rank=0),
    ]
    tree = projects.build(found, None, key, key)
    assert ids(tree.rows()) == [
        (0, "p"),
        (1, "q"),
        (2, "q1"),
        (1, "p1"),
        (0, "w"),
        (1, "w1"),
        (0, "r"),
    ]
    # With the same counts, the sequence of `key` stays.
    tree = projects.build([s("b", rank=4), s("a", rank=4)], None, key, key)
    assert ids(tree.rows()) == [(0, "b"), (0, "a")]
    # With no rank, only `key`.
    tree = projects.build(found, None, key)
    assert [sid for d, sid in ids(tree.rows()) if d == 0] == ["r", "w", "p"]


def test_a_cycle_of_shown_projects_goes_to_the_top_level() -> None:
    tree = projects.build([s("x", under="y"), s("y", under="x")], None, key)
    assert sorted(sid for _, sid in ids(tree.rows())) == ["x", "y"]


def test_the_brief_line() -> None:
    assert projects.brief_line(0, False) == ""
    assert projects.brief_line(1, False) == (
        "- This session is the project of 1 open session. Load the skill "
        "hyperspace:projects before you change, report on, or mark done this work."
    )
    assert "of 3 open sessions. Read the skill" in projects.brief_line(3, False, "Read")
    # The text of the spec, which wraps at 78 columns.
    spec = (SPEC.read_text().split("```\n- This session", 1)[1]).split("```", 1)[0]
    text = " ".join(("- This session" + spec).split())
    assert projects.brief_line(7, True).replace("7", "N") == text


def test_the_summary_is_saved_for_ten_minutes(
    state: State, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[int] = []
    body: SessionStateBody = {  # type: ignore[typeddict-item]
        "state": "normal",
        "lease": {"state": "free", "since": "x"},
        "under": 2,
        "project": {"project": "root", "rule": "default", "seq": 0, "root": True},
    }

    def fetch() -> SessionStateBody | None:
        reads.append(1)
        return body

    assert projects.summary(state, H, "s1", fetch) == (2, True)
    assert projects.summary(state, H, "s1", fetch) == (2, True)
    assert len(reads) == 1
    now = time.time()
    monkeypatch.setattr(projects.time, "time", lambda: now + projects.SUMMARY_AGE + 1)
    assert projects.summary(state, H, "s1", fetch) == (2, True)
    assert len(reads) == 2
    # An older server gives no project fields: no line.
    assert projects.summary(state, H, "s2", lambda: {"state": "normal"}) is None  # type: ignore[arg-type,return-value]
    assert projects.summary(state, H, "s3", lambda: None) is None
    state.put("project_summary:claude-code:s4", "not json")
    assert projects.summary(state, H, "s4", fetch) == (2, True)
    assert json.loads(state.get("project_summary:claude-code:s4") or "")["under"] == 2


def test_the_first_session_of_a_process_claims_its_project(state: State) -> None:
    projects.save_process_project(state, "agy", 41, "100", "p1")
    assert not projects.claim_process_project(state, "agy", 42, "100", "s0")
    assert projects.claim_process_project(state, "agy", 41, "100", "s1")
    saved = state.get("launch_project:agy:s1")
    assert saved is not None
    assert json.loads(saved) == {"project": "p1", "source_kind": "user"}
    # A process claims once: a later session of it has no saved project.
    assert not projects.claim_process_project(state, "agy", 41, "100", "s2")


def test_a_reused_pid_does_not_claim_the_project(state: State) -> None:
    projects.save_process_project(state, "agy", 41, "100", "p1")
    assert not projects.claim_process_project(state, "agy", 41, "200", "s1")
    assert state.items("process_project:") == []
    assert state.items("launch_project:") == []


def test_projects_of_processes_that_are_gone_are_removed(state: State) -> None:
    for pid in (41, 42, 43):
        projects.save_process_project(state, "agy", pid, "100", "p1")
    projects.drop_process_project(state, "agy", 41)
    # 43 stopped: no start time. A process of the old pid has a new one.
    now = {42: "100", 43: ""}
    projects.drop_gone_process_projects(state, "agy", now.__getitem__)
    assert [k for k, _ in state.items("process_project:")] == ["process_project:agy:42"]
    now[42] = "300"
    projects.drop_gone_process_projects(state, "agy", now.__getitem__)
    assert state.items("process_project:") == []
    projects.save_process_project(state, "agy", 42, "100", "p1")
    assert [k for k, _ in state.items("process_project:")] == ["process_project:agy:42"]
    projects.save_project(state, "agy", "s1", "p1", "user", None)
    projects.drop_project(state, "agy", "s1")
    assert state.items("launch_project:") == []
