# vim: filetype=python
"""Transcript search on the client: the extraction of the harness plugins,
the text step of the sync, the backfill, `hyperspace search`, and the search
group of the attach list (see the transcript search spec)."""

from __future__ import annotations

import curses
import json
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
    tool_result,
)
from hyperspace_client import registry
from hyperspace_client.attach import (
    HYBRID_DELAY,
    SEARCH_TITLE,
    TEXT_DELAY,
    Row,
    rows,
)
from hyperspace_client.builtin.agy.search import passages as agy_passages
from hyperspace_client.builtin.claude_code.search import EXTRACTOR
from hyperspace_client.builtin.claude_code.search import passages as cc_passages
from hyperspace_client.cli import _sweep, backfill_search, print_search
from hyperspace_client.config import Config
from hyperspace_client.textsync import STATE_KEY
from hyperspace_harness_codex.search import passages as codex_passages
from hyperspace_protocol import (
    MAX_PASSAGE,
    SNIPPET_END,
    SNIPPET_START,
    SearchMode,
    SearchResponse,
    SessionSummary,
)
from test_e2e_attach import Recorder, Screen, no_terminal, picker  # noqa: F401

WS = "/home/wlritchi/hyperspace"


def lines(*records: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(r).encode() + b"\n" for r in records)


# --- Extraction ------------------------------------------------------------------


def test_claude_code_passages() -> None:
    call = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "Bash",
                    "input": {"command": "git status"},
                },
                {"type": "thinking", "thinking": "secret thoughts"},
            ],
        },
    }
    meta = {**prompt("a meta prompt"), "isMeta": True}
    side = {**text_reply("side chain"), "isSidechain": True}
    data = lines(
        prompt("Find the lease bug"),
        meta,
        text_reply("I will look at the lease code."),
        call,
        tool_result(),
        side,
    )
    found = cc_passages(data + b'{"partial"')
    assert [(p["role"], p["text"]) for p in found] == [
        ("user", "Find the lease bug"),
        ("agent", "I will look at the lease code."),
        ("tool", "Bash git status"),
    ]
    first = found[0]
    assert data[first["start"] : first["end"]] == lines(prompt("Find the lease bug"))


def test_long_text_is_cut() -> None:
    found = cc_passages(lines(prompt("é" * MAX_PASSAGE)))
    assert len(found[0]["text"].encode()) <= MAX_PASSAGE
    assert found[0]["text"].endswith("…")


def test_agy_passages() -> None:
    data = lines(
        {
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>\nFix the build\n</USER_REQUEST>\n<time>now</time>",
        },
        {"type": "SYSTEM_MESSAGE", "content": "a system message"},
        {
            "type": "PLANNER_RESPONSE",
            "content": "Running the build.",
            "thinking": "hidden",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "make", "Wait": 5}}
            ],
        },
        {"type": "GENERIC", "content": "build output"},
    )
    assert [(p["role"], p["text"]) for p in agy_passages(data)] == [
        ("user", "Fix the build"),
        ("agent", "Running the build."),
        ("tool", "run_command make 5"),
    ]


def test_codex_passages() -> None:
    data = lines(
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Hi"}},
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": []},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "input": "text(await tools.exec_command({cmd:`ls`}))",
            },
        },
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "Done"}},
        {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
    )
    assert [(p["role"], p["text"]) for p in codex_passages(data)] == [
        ("user", "Hi"),
        ("tool", "exec text(await tools.exec_command({cmd:`ls`}))"),
        ("agent", "Done"),
    ]


# --- Sync and backfill -------------------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(tmp_path / "data")
    yield s
    s.close()


@pytest.fixture
def fake(tmp_path: Path) -> FakeClaude:
    return FakeClaude(tmp_path / "claude")


def requests(server: Server) -> list[str]:
    """The method and path of each later request of the last client."""
    seen: list[str] = []

    def hook(request: httpx.Request) -> None:
        seen.append(f"{request.method} {request.url.path}")

    server.clients[-1].event_hooks["request"].append(hook)
    return seen


def sids(body: SearchResponse) -> list[tuple[str, str]]:
    return [(r["session"]["session_id"], r["match"]) for r in body["results"]]


def test_the_sync_sends_the_text(
    server: Server, fake: FakeClaude, tmp_path: Path
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    cfg = Config(host="laptop", state_dir=tmp_path / "state")
    t = fake.transcript(WS)
    sid = t.stem
    fake.write(t, prompt("Deploy the frobnicator"), text_reply("Deploying now."))
    _sweep(cfg, ctx, None)
    assert sids(ctx.api.search("frobnicator")) == [(sid, "text")]
    keys = [k for k, _ in ctx.state.items("search_text:")]
    assert len(keys) == 1
    assert ctx.state.get(keys[0]) == f"{EXTRACTOR} {t.stat().st_size}"
    # Nothing new: no text request.
    seen = requests(server)
    _sweep(cfg, ctx, None)
    assert not [r for r in seen if r.endswith("/text")]
    # New records: only their text.
    fake.write(t, text_reply("The widget is out."))
    _sweep(cfg, ctx, None)
    assert [r for r in seen if r.endswith("/text")] == [
        r for r in seen if r.startswith("PUT") and r.endswith("/text")
    ]
    assert sids(ctx.api.search("widget")) == [(sid, "text")]
    assert ctx.api.search("deploying")["results"][0]["snippets"] == [
        {"role": "agent", "text": f"{SNIPPET_START}Deploying{SNIPPET_END} now."}
    ]


def test_the_backfill_sends_what_the_server_lacks(
    server: Server, fake: FakeClaude, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    cfg = Config(host="laptop", state_dir=tmp_path / "state")
    t = fake.transcript(WS)
    fake.write(t, prompt("Rotate the credentials"), text_reply("Rotated."))
    _sweep(cfg, ctx, None)
    index = server.store.search_index()
    index.delete_generations(sorted(index.generations()))
    assert ctx.api.search("credentials")["results"] == []
    harnesses = [registry.get("claude-code")]
    api = server.api("laptop")
    assert backfill_search(api, cfg, harnesses, {}, dry_run=True) == (
        t.stat().st_size,
        1,
    )
    assert ctx.api.search("credentials")["results"] == []
    assert backfill_search(api, cfg, harnesses, {}, dry_run=False)[1] == 1
    assert sids(ctx.api.search("credentials")) == [(t.stem, "text")]
    # All covered: nothing to send.
    assert backfill_search(api, cfg, harnesses, {}, dry_run=False) == (0, 0)
    capsys.readouterr()
    assert print_search(ctx.api.search("credentials"), True) == 0
    out = capsys.readouterr().out
    assert t.stem in out and "user: Rotate the credentials" in out


def test_the_state_key_names_the_generation() -> None:
    assert STATE_KEY.format("h", "s", "g") == "search_text:h:s:g"


# --- The attach list -----------------------------------------------------------------


def summary(sid: str, title: str, done: bool = False) -> SessionSummary:
    state: dict[str, Any] = {
        "state": "normal",
        "lease": {"state": "held", "host": "laptop"},
    }
    if done:
        state["status"] = {"seq": 1, "status": "done"}
    return {
        "harness": "claude-code",
        "session_id": sid,
        "metadata": {"title": title, "workspace": WS},
        "state": state,  # pyright: ignore[reportAssignmentType]
    }


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class Timed(Screen):
    """A screen where a float is a wait for a key of that many seconds: it
    moves the clock, and gives no key."""

    def __init__(self, clock: Clock, *keys: str | float) -> None:
        super().__init__(*keys)  # pyright: ignore[reportArgumentType]
        self.clock = clock

    def get_wch(self) -> int | str:
        key: object = self.keys[0]
        if isinstance(key, float):
            self.keys.pop(0)
            self.clock.now += key
            raise curses.error("no input")
        return super().get_wch()


def answer(*found: tuple[SessionSummary, str]) -> SearchResponse:
    return {
        "results": [
            {
                "session": s,
                "match": "text",
                "snippets": [{"role": "agent", "text": snip}],
            }
            for s, snip in found
        ],
        "semantic": False,
    }


@pytest.mark.usefixtures("no_terminal")
def test_the_attach_filter_searches_after_pauses() -> None:
    loaded = rows([summary("a" * 8 + "-open", "Lease work")], {}, "laptop")
    old = summary("b" * 8 + "-old", "Old session", done=True)
    asked: list[tuple[str, SearchMode]] = []

    def search(query: str, mode: SearchMode) -> SearchResponse:
        asked.append((query, mode))
        return answer(
            (loaded[0].summary, "no matter"),
            (old, f"the {SNIPPET_START}lease{SNIPPET_END} moved"),
        )

    def rows_of(found: list[SessionSummary]) -> list[Row]:
        return rows(found, {}, "laptop")

    clock = Clock()
    p = picker(loaded, Recorder())
    p.clock = clock
    p.search = search
    p.rows_of = rows_of

    screen = Timed(
        clock,
        ord("/"),
        "l",
        "e",
        "a",
        "s",
        0.1,
        "e",
        TEXT_DELAY + 0.01,
        HYBRID_DELAY,
        0.1,
        "\n",
        ord("q"),
    )
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    # No search before the pause, none for the old text, and one for each mode.
    assert asked == [("lease", "text"), ("lease", "hybrid")]
    shown = p.visible()
    assert [r.session_id for r in shown] == [loaded[0].session_id, old["session_id"]]
    assert p._heading(shown[1]) == SEARCH_TITLE  # pyright: ignore[reportPrivateUsage]
    text = "\n".join(screen.lines[y] for y in sorted(screen.lines))
    assert SEARCH_TITLE in text and "the lease moved" in text
    # A different filter text hides the results of the old one.
    p.text = "other"
    assert [r.session_id for r in p.visible()] == []


@pytest.mark.usefixtures("no_terminal")
def test_a_failed_search_runs_once() -> None:
    calls: list[str] = []

    def search(query: str, mode: SearchMode) -> SearchResponse:
        calls.append(mode)
        raise httpx.ConnectError("down")

    clock = Clock()
    p = picker([], Recorder())
    p.clock = clock
    p.search = search

    screen = Timed(
        clock, ord("/"), "a", "b", "c", TEXT_DELAY + 0.01, 0.1, 0.1, "\x1b", ord("q")
    )
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert calls == ["text"]
    assert p.status == "the search failed"
    assert p.text == ""
