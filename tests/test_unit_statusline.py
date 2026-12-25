"""The same session status in a command and a Codex MCP resource."""

import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from wcwidth import wcswidth

from _hs import MemoryKeyring
from hyperspace_client import cli, registry
from hyperspace_client.kits import statusline as sl
from hyperspace_client.status import printable
from hyperspace_harness_codex import HARNESS
from hyperspace_harness_codex.statusline import STATE, URI


@pytest.mark.parametrize(
    ("event", "label", "color"),
    [
        ({"status": "working"}, "working", "#8AADF4"),
        ({"status": "waiting", "wake": "local"}, "waiting:local", "#8AADF4"),
        ({"status": "waiting", "wake": "message"}, "waiting:message", "#8AADF4"),
        ({"status": "ready", "reason": "asked"}, "ready:asked", "#EED49F"),
        ({"status": "ready", "reason": "idle"}, "ready:idle", "#A6DA95"),
        ({"status": "done"}, "done", "#939AB7"),
    ],
)
def test_execution(event, label, color):
    item = sl.segment({"status": event}, 40)
    assert item == sl.Segment(label, color)
    assert printable(item.ansi(80)) == label


def test_requests_keep_execution_and_wake():
    for event, label in [
        ({"status": "working"}, "working:asked"),
        ({"status": "ready", "reason": "idle"}, "ready:asked"),
        ({"status": "waiting", "wake": "local"}, "waiting:local"),
        ({"status": "done"}, "done"),
    ]:
        state = {
            "status": event,
            "requests": {"outstanding": 3, "urgent": 1, "blocked": 2},
        }
        item = sl.segment(state, 40)
        assert item.label == label
        assert item.urgent and item.attention == "3 !1 B2"
        assert printable(item.ansi(80)) == f"{label} 3 !1 B2"
        assert "!" in printable(item.ansi(14))
    assert (
        sl.segment(
            {
                "status": {"status": "ready", "reason": "asked"},
                "requests": {"outstanding": 0},
            },
            40,
        ).label
        == "ready:asked"
    )


def test_untrusted_text_and_cell_width(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    note = "\x1b]52;c;secret\x07hello\t\n\x1b[31m界\x00\x9b\u202e" + "🌍" * 200
    state = {"status": {"status": "working", "note": note}}
    item = sl.segment(state, 12)
    assert item.note == "hello 界🌍…"
    assert item.ansi(80).startswith("\x1b[38;2;138;173;244mworking\x1b[0m")
    assert sl.segment(state, 0).note == ""
    monkeypatch.setenv("NO_COLOR", "1")
    for width in range(30):
        line = item.ansi(width)
        assert line.isprintable() and wcswidth(line) <= width
        if width >= 7:
            assert line.startswith("working")
    assert sl.segment({}, 40) is None
    assert sl.segment({"status": {"status": "unknown"}}, 40) is None


@pytest.mark.parametrize(
    ("name", "payload", "expected"),
    [
        (
            "agy",
            {"conversation_id": "shown", "session_id": "other", "terminal_width": 17},
            "working note…\n",
        ),
        ("claude-code", {"session_id": "shown"}, "working note here\n"),
    ],
)
def test_command(monkeypatch, capsys, name, payload, expected):
    calls = []

    def read(harness, sid, width):
        calls.append((harness, sid, width))
        return sl.Segment("working", sl.BLUE, note="note here")

    monkeypatch.setattr(sl, "_read", read)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "50")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "parent")
    for raw in (
        "bad",
        "null",
        "{}",
        '{"session_id":"../bad","conversation_id":""}',
        json.dumps(payload),
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert cli.main(["statusline", "--harness", name, "--note-width", "20"]) == 0
    assert calls == [(name, "shown", 20)]
    assert capsys.readouterr() == (expected, "")


def test_never_unlocks(tmp_path: Path, monkeypatch, fake_keyring: MemoryKeyring):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HYPERSPACE_URL", "http://localhost")
    monkeypatch.setenv("HYPERSPACE_HOST", "test")
    assert sl.StatusLine("agy", 40).read("session") is None
    assert fake_keyring.reads == 0


def test_slow_read_cannot_leak_to_another_session(monkeypatch):
    gate = threading.Event()
    started = threading.Event()
    calls = []

    def slow(harness, sid, width):
        calls.append(sid)
        started.set()
        gate.wait(3)
        return sl.Segment("done", sl.GREY)

    monkeypatch.setattr(sl, "_read", slow)
    monkeypatch.setattr(sl, "DEADLINE", 0.05)
    line = sl.StatusLine("codex", 40)
    before = time.monotonic()
    try:
        assert line.read("old") is None
        assert started.wait(1)
        assert line.read("new") is None
        assert calls == ["old"]
        assert time.monotonic() - before < 1.5
    finally:
        gate.set()
        line._worker.join(1)
    assert line.read("old") is None
    assert line.read("new").label == "done"
    assert calls == ["old", "new"]


def test_mcp_reads_the_displayed_thread(monkeypatch, capsys):
    calls = []

    def read(harness, sid, width):
        calls.append((harness, sid))
        if sid == "offline":
            raise OSError("disconnected")
        return sl.segment({"status": {"status": "done", "note": sid}}, width)

    def resource(sid):
        snapshot = {
            "config": {
                "statusline_items": ["current-dir", "model", "context-used", "unknown"]
            },
            "thread": {
                "id": sid,
                "workspace": {"cwd": "/src/project"},
                "model": {"display_name": "Test\x1b[31m"},
                "usage": {"context": {"used_percentage": 42}},
            },
        }
        return ("resources/read", {"uri": URI, "_meta": {STATE: snapshot}})

    monkeypatch.setattr(sl, "_read", read)
    monkeypatch.setenv("CODEX_THREAD_ID", "parent")
    requests = [
        ("initialize", {}),
        ("tools/list", {}),
        ("resources/list", {}),
        ("resources/read", {"uri": "ui://other"}),
        resource("one"),
        resource("one"),
        resource("two"),
        resource("offline"),
        resource(None),
    ]
    stream = '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
    stream += "".join(
        json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        + "\n"
        for i, (method, params) in enumerate(requests)
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(stream))
    registry.use({"codex": HARNESS})
    try:
        assert cli.main(["statusline", "--harness", "codex"]) == 0
    finally:
        registry.use(None)
    output, err = capsys.readouterr()
    assert err == ""
    replies = [json.loads(row) for row in output.splitlines()]
    assert [r["id"] for r in replies] == list(range(len(requests)))
    assert "resources" in replies[0]["result"]["capabilities"]
    tool = replies[1]["result"]["tools"][0]
    assert tool["_meta"]["ui"]["visibility"] == ["app"]
    assert tool["_meta"]["openai/ui"]["entrypoints"] == [
        {"type": "statusline", "resourceUri": URI}
    ]
    assert replies[2]["result"]["resources"][0]["uri"] == URI
    assert "error" in replies[3]
    for reply, sid in zip(replies[4:], ["one", "one", "two", None, None], strict=True):
        (resource_item,) = reply["result"]["contents"]
        assert resource_item["mimeType"] == "application/json"
        assert resource_item["uri"] == URI
        tree = json.loads(resource_item["text"])
        assert tree["props"]["maxLines"] == 1
        fields = [t["children"][0] for t in tree["children"] if isinstance(t, dict)]
        context = ["project", "Test", "42% used"]
        assert fields == (["done", *context, sid] if sid else context)
    assert calls == [("codex", "one"), ("codex", "two"), ("codex", "offline")]


def test_requests_without_a_status():
    item = sl.segment({"requests": {"outstanding": 2}}, 40)
    assert item == sl.Segment("asked", sl.YELLOW, "2")


def test_codex_usage_fields_without_a_server():
    from hyperspace_harness_codex.statusline import render

    snapshot = {
        "thread": {
            "usage": {
                "total": {
                    "total_input_tokens": 1200,
                    "cache_read_input_tokens": 400,
                    "output_tokens": 300,
                },
                "cost": {"total_cost_usd": 1.2},
            }
        },
        "account": {
            "rate_limits": [
                {
                    "limit_id": "codex",
                    "primary_limit": None,
                    "secondary_limit": {"window_minutes": 10080, "used_percent": 25},
                }
            ]
        },
        "config": {
            "statusline_items": ["weekly-limit", "used-tokens", "estimated-thread-cost"]
        },
    }
    tree = render(sl.StatusLine("codex", 40), snapshot)
    assert [item["children"][0] for item in tree["children"][::2]] == [
        "week 75% left",
        "1,100 used",
        "$1.20",
    ]
