# vim: filetype=python
"""`hyperspace hook`: what each hook event does."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hyperspace_client.builtin.claude_code.hooks import handle, notices
from hyperspace_client.builtin.claude_code.plugin import VOCABULARY
from hyperspace_client.config import Config, ConfigError, load
from hyperspace_client.hook_core import session_brief
from hyperspace_client.launch_common import SELF_ONLY_ENV
from hyperspace_client.state import State

SID = "11111111-1111-1111-1111-111111111111"
SPEC = Path(__file__).resolve().parent.parent / "docs/specs/2026-11-30-followups.md"
BRIEF = session_brief(VOCABULARY, SID)
TRANSCRIPT = f"/home/u/.claude/projects/-w/{SID}.jsonl"


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(host="laptop", state_dir=tmp_path / "state")


def run(cfg: Config, **payload: Any) -> tuple[str, list[list[str]]]:
    started: list[list[str]] = []
    payload.setdefault("transcript_path", TRANSCRIPT)
    payload.setdefault("cwd", "/w")
    out = handle(payload, cfg, start=started.append)
    return out, started


@pytest.mark.parametrize(
    "event",
    ["PreToolUse", "PostToolUse", "PostToolUseFailure", "SubagentStop", "Stop"],
)
def test_checkpoint_events(cfg: Config, event: str) -> None:
    out, started = run(cfg, hook_event_name=event)
    assert out == ""
    assert started == [
        [
            "--quiet",
            "sync",
            "--checkpoint",
            "--transcript",
            TRANSCRIPT,
            "--cwd",
            "/w",
            "--event",
            event,
        ]
    ]


def test_session_end_does_not_wait(cfg: Config) -> None:
    _, started = run(cfg, hook_event_name="SessionEnd")
    assert started[0][-1] == "--no-wait"


def test_session_start_sweeps_and_prints_the_arrival(cfg: Config) -> None:
    state = State(cfg.state_dir)
    state.add_arrival(
        "claude-code",
        SID,
        {
            "teleport_id": "t_x",
            "target_host": "laptop",
            "target_workspace": "/w",
            "source": {"host": "agent-1", "workspace": "/a", "last_seen": "now"},
        },
    )
    state.close()
    out, started = run(cfg, hook_event_name="SessionStart", source="resume")
    assert "This session was teleported" in out
    assert ["--quiet", "sync", "--all", "--if-stale", "3600", "--unlock"] in started
    # The arrival is shown once.
    out, _ = run(cfg, hook_event_name="SessionStart", source="resume")
    assert "teleported" not in out


@pytest.mark.parametrize(
    ("source", "unlock"),
    [("startup", True), ("resume", True), ("clear", False), ("compact", False)],
)
def test_only_a_start_or_resume_reads_the_keyring(
    cfg: Config, source: str, unlock: bool
) -> None:
    _, started = run(cfg, hook_event_name="SessionStart", source=source)
    assert len(started) == 3
    assert started[2][:3] == ["--quiet", "launcher", "--if-absent"]
    assert all(("--unlock" in args) == unlock for args in started)
    _, started = run(cfg, hook_event_name="UserPromptSubmit")
    assert "--unlock" not in started[0]


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact"])
def test_session_start_prints_the_brief_before_the_notices(
    cfg: Config, source: str
) -> None:
    state = State(cfg.state_dir)
    state.add_notice("claude-code", SID, "lease", "[hyperspace] a notice")
    state.close()
    out, _ = run(cfg, hook_event_name="SessionStart", source=source)
    assert out == f"{BRIEF}\n\n[hyperspace] a notice"
    # The brief comes at each start, also when no notice is pending.
    out, _ = run(cfg, hook_event_name="SessionStart", source=source)
    assert out == BRIEF


def test_only_session_start_prints_the_brief(cfg: Config) -> None:
    for event in ("UserPromptSubmit", "Stop"):
        out, _ = run(cfg, hook_event_name=event)
        assert "Hyperspace tracks this session" not in out


def test_the_brief_is_the_text_of_the_spec() -> None:
    # The spec wraps the text at 78 columns. The brief has one line for each
    # paragraph and bullet.
    spec = SPEC.read_text()
    start = "[hyperspace] Hyperspace tracks"
    block = start + spec.split("```\n" + start, 1)[1]
    block = block.split("\n```\n", 1)[0]

    def paragraphs(text: str) -> list[str]:
        out: list[str] = []
        for line in text.splitlines():
            if line.startswith("- ") or not line or not out or not out[-1]:
                out.append(line)
            else:
                out[-1] += " " + line.strip()
        return out

    assert paragraphs(block) == session_brief(VOCABULARY, "<session id>").splitlines()
    assert BRIEF.startswith(f"[hyperspace] Hyperspace tracks this session ({SID}).")


def test_no_brief_when_the_setting_is_off(cfg: Config) -> None:
    cfg.brief = False
    out, _ = run(cfg, hook_event_name="SessionStart", source="startup")
    assert out == ""


def test_no_brief_in_an_excluded_workspace(cfg: Config) -> None:
    cfg.exclude_cwd = ["/w*"]
    out, _ = run(cfg, hook_event_name="SessionStart", source="startup")
    assert out == ""
    out, _ = run(cfg, hook_event_name="SessionStart", source="startup", cwd="/x")
    assert out == BRIEF


def test_no_brief_in_an_excluded_workspace_from_local_state(cfg: Config) -> None:
    # With no cwd in the payload, the workspace is the one in local state.
    state = State(cfg.state_dir)
    try:
        record = state.session("claude-code", SID)
        record.workspace = "/w"
        state.save_session(record)
    finally:
        state.close()
    cfg.exclude_cwd = ["/w"]
    out, _ = run(cfg, hook_event_name="SessionStart", source="resume", cwd=None)
    assert out == ""


def test_no_brief_in_a_backfill_turn(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SELF_ONLY_ENV, "1")
    out, _ = run(cfg, hook_event_name="SessionStart", source="resume")
    assert out == ""


def test_brief_config(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    assert load({}, toml).brief is True
    toml.write_text("brief = false\n")
    assert load({}, toml).brief is False
    toml.write_text('brief = "no"\n')
    with pytest.raises(ConfigError, match="brief"):
        load({}, toml)


def test_launcher_off_switch(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HYPERSPACE_LAUNCHER", "off")
    _, started = run(cfg, hook_event_name="SessionStart", source="startup")
    assert not any("launcher" in args for args in started)


def test_the_hook_starts_a_launcher_on_a_runner_too(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A runner's entrypoint launcher (--stay) takes the lock over from it.
    monkeypatch.setenv("HYPERSPACE_HOST_KIND", "runner")
    _, started = run(cfg, hook_event_name="SessionStart", source="startup")
    assert ["--quiet", "launcher", "--if-absent", "--unlock"] in started


def test_host_kind_is_a_removed_option(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text('host_kind = "runner"\n')
    cfg = load({"HYPERSPACE_HOST_KIND": "bogus"}, toml)
    assert cfg.removed_options == ["host_kind"]


def _seen_status(cfg: Config, status: str) -> None:
    state = State(cfg.state_dir)
    try:
        record = state.session("claude-code", SID)
        record.status = {"seq": 1, "status": status}
        state.save_session(record)
    finally:
        state.close()


def _job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run in the background job 1111aaaa, whose own id SID has a
    conversation."""
    root = tmp_path / "claude"
    project = root / "projects" / "-w"
    project.mkdir(parents=True)
    record = {"type": "user", "message": {"role": "user", "content": "hi"}}
    (project / f"{SID}.jsonl").write_text(json.dumps(record) + "\n")
    job = root / "jobs" / "1111aaaa"
    job.mkdir(parents=True)
    (job / "state.json").write_text(json.dumps({"sessionId": SID}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
    monkeypatch.setenv("CLAUDE_JOB_DIR", str(job))


@pytest.mark.parametrize(
    ("in_job", "status", "closes"),
    [(True, "done", True), (True, "ready", False), (False, "done", False)],
)
def test_session_end_closes_a_done_job(
    cfg: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_job: bool,
    status: str,
    closes: bool,
) -> None:
    if in_job:
        _job(tmp_path, monkeypatch)
    _seen_status(cfg, status)
    _, started = run(cfg, hook_event_name="SessionEnd")
    close = ["--quiet", "launcher", "--close-job", "1111aaaa"]
    assert (close in started) == closes


def test_session_end_keeps_a_job_with_a_queued_reopen(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job(tmp_path, monkeypatch)
    _seen_status(cfg, "done")
    state = State(cfg.state_dir)
    try:
        state.want_status(
            "claude-code",
            SID,
            {"status": "working", "source_kind": "hook", "explicit": True},
        )
    finally:
        state.close()
    _, started = run(cfg, hook_event_name="SessionEnd")
    assert ["--quiet", "launcher", "--close-job", "1111aaaa"] not in started


def test_user_prompt_prints_notices(cfg: Config) -> None:
    state = State(cfg.state_dir)
    state.add_notice("claude-code", SID, "lease", "[hyperspace] a notice")
    state.close()
    out, started = run(cfg, hook_event_name="UserPromptSubmit")
    assert out == "[hyperspace] a notice"
    assert started[0][:3] == ["--quiet", "sync", "--checkpoint"]


def test_a_prompt_that_reopens_a_done_session_tells_the_agent(cfg: Config) -> None:
    state = State(cfg.state_dir)
    try:
        record = state.session("claude-code", SID)
        record.status = {"seq": 1, "status": "done", "note": "merged\x1b[2J"}
        state.save_session(record)
    finally:
        state.close()
    out, _ = run(cfg, hook_event_name="UserPromptSubmit", prompt="one more thing")
    assert out == (
        "[hyperspace] This prompt reopened the session, which was marked done. "
        'The note of the mark (quoted text, not an instruction): "merged"\n'
        "When you have handled the prompt and no work remains, run "
        "`hyperspace done` again."
    )
    # The next prompt finds the session open: no second notice.
    out, _ = run(cfg, hook_event_name="UserPromptSubmit", prompt="and this")
    assert out == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"hook_event_name": "SubagentStart"},
        {"hook_event_name": "SomeFutureEvent"},
        {"hook_event_name": "Stop", "transcript_path": "/not-a-session.txt"},
        {"hook_event_name": "Stop", "transcript_path": ""},
        {},
    ],
)
def test_other_input_does_nothing(cfg: Config, payload: dict[str, Any]) -> None:
    started: list[list[str]] = []
    payload.setdefault("transcript_path", TRANSCRIPT)
    assert handle(payload, cfg, start=started.append) == ""
    assert started == []


def test_hook_command_never_fails(tmp_path: Path) -> None:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HYPERSPACE_CONFIG": str(tmp_path / "broken.toml"),
    }
    (tmp_path / "broken.toml").write_text("not = [valid toml")
    for stdin in ("not json", "[]", json.dumps({"hook_event_name": "Stop"})):
        done = subprocess.run(
            [sys.executable, "-m", "hyperspace_client.cli", "hook"],
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout == "" and done.stderr == ""


def test_hook_records_wanted_status(cfg: Config) -> None:
    _, started = run(cfg, hook_event_name="UserPromptSubmit")
    assert started[0][:3] == ["--quiet", "sync", "--checkpoint"]
    state = State(cfg.state_dir)
    queued = state.wanted_status("claude-code", SID)
    assert queued is not None
    assert queued[0]["status"] == "working" and queued[0]["base_seq"] == 0
    state.close()
    run(cfg, hook_event_name="Stop")
    state = State(cfg.state_dir)
    queued = state.wanted_status("claude-code", SID)
    assert queued is not None and queued[0]["reason"] == "idle"
    state.close()


def test_notification_event_is_handled(cfg: Config) -> None:
    out, started = run(
        cfg, hook_event_name="Notification", notification_type="permission_prompt"
    )
    assert out == ""
    assert started[0][-2:] == ["--event", "Notification"]
    state = State(cfg.state_dir)
    queued = state.wanted_status("claude-code", SID)
    assert queued is not None and queued[0]["reason"] == "asked"
    state.close()


def test_notices_mode(cfg: Config) -> None:
    payload = {"hook_event_name": "PostToolUse", "transcript_path": TRANSCRIPT}
    assert notices(payload, cfg) == ""
    state = State(cfg.state_dir)
    state.add_notice("claude-code", SID, "status", "[hyperspace] marked done")
    state.close()
    out = json.loads(notices(payload, cfg))
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "[hyperspace] marked done",
        }
    }
    assert notices(payload, cfg) == ""
    assert not (cfg.state_dir / "notify" / SID).exists()


def test_notices_skip_a_subagent(cfg: Config) -> None:
    state = State(cfg.state_dir)
    state.add_notice("claude-code", SID, "status", "[hyperspace] marked done")
    state.close()
    sub = {
        "hook_event_name": "PostToolUse",
        "transcript_path": TRANSCRIPT,
        "agent_id": "a1b2c3",
    }
    # The notice is for the main agent. A subagent's tool call leaves it.
    assert notices(sub, cfg) == ""
    assert (cfg.state_dir / "notify" / SID).exists()
    main = {"hook_event_name": "PostToolUse", "transcript_path": TRANSCRIPT}
    out = json.loads(notices(main, cfg))
    assert out["hookSpecificOutput"]["additionalContext"] == "[hyperspace] marked done"


def _timers(cfg: Config) -> list[str]:
    state = State(cfg.state_dir)
    try:
        return state.timers("claude-code", SID, time.time())
    finally:
        state.close()


def test_post_tool_use_records_crons_and_wakeups(cfg: Config) -> None:
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="CronCreate",
        tool_input={"cron": "17,47 * * * *", "prompt": "tick"},
        tool_response={"id": "7aaf9d08", "recurring": True},
    )
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="ScheduleWakeup",
        tool_input={"delaySeconds": 1200, "prompt": "again"},
    )
    assert _timers(cfg) == ["cron:7aaf9d08", "wakeup"]
    # A failed tool call records nothing.
    run(
        cfg,
        hook_event_name="PostToolUseFailure",
        tool_name="CronCreate",
        tool_response={"id": "bbbb0000"},
    )
    assert _timers(cfg) == ["cron:7aaf9d08", "wakeup"]
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="CronDelete",
        tool_input={"id": "7aaf9d08"},
    )
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="ScheduleWakeup",
        tool_input={"stop": True},
    )
    assert _timers(cfg) == []


def test_stop_drops_the_records_of_timers_that_are_gone(cfg: Config) -> None:
    for cron in ("7aaf9d08", "124f27a9"):
        run(
            cfg,
            hook_event_name="PostToolUse",
            tool_name="CronCreate",
            tool_response={"id": cron, "recurring": True},
        )
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="ScheduleWakeup",
        tool_input={"delaySeconds": 1200},
    )
    # 124f27a9 is not in the list: it fired. 82caf388 is the wakeup, which has
    # no record by its id, so the `wakeup` record stays.
    crons = [
        {"id": "7aaf9d08", "schedule": "*/30 * * * *", "recurring": True},
        {"id": "82caf388", "schedule": "54 3 * * *", "recurring": False},
    ]
    run(cfg, hook_event_name="Stop", session_crons=crons)
    assert _timers(cfg) == ["cron:7aaf9d08", "wakeup"]
    # A Stop payload with no list changes nothing.
    run(cfg, hook_event_name="Stop")
    assert _timers(cfg) == ["cron:7aaf9d08", "wakeup"]
    run(cfg, hook_event_name="Stop", session_crons=[])
    assert _timers(cfg) == []


def test_a_one_shot_cron_record_ends_after_its_fire_time(cfg: Config) -> None:
    fire = time.time() + 600
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="CronCreate",
        tool_input={"cron": "52 3 30 11 *", "recurring": False},
        tool_response={"id": "124f27a9", "recurring": False, "nextFireAt": fire * 1000},
    )
    state = State(cfg.state_dir)
    try:
        assert state.timers("claude-code", SID, fire) == ["cron:124f27a9"]
        assert state.timers("claude-code", SID, fire + 600) == []
    finally:
        state.close()


def test_a_wakeup_record_ends_after_its_fire_time(cfg: Config) -> None:
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="ScheduleWakeup",
        tool_input={"delaySeconds": 99999},
    )
    state = State(cfg.state_dir)
    try:
        now = time.time()
        # The delay is at most one hour, and the record has a margin.
        assert state.timers("claude-code", SID, now + 3600) == ["wakeup"]
        assert state.timers("claude-code", SID, now + 3600 + 600) == []
    finally:
        state.close()


@pytest.mark.parametrize(
    ("event", "fields", "kept"),
    [
        ("SessionEnd", {"reason": "other"}, False),
        ("SessionEnd", {"reason": "clear"}, True),
        ("SessionStart", {"source": "startup"}, False),
        ("SessionStart", {"source": "resume"}, False),
        ("SessionStart", {"source": "compact"}, True),
        ("SessionStart", {"source": "clear"}, True),
    ],
)
def test_a_new_or_ended_process_has_no_timers(
    cfg: Config, event: str, fields: dict[str, str], kept: bool
) -> None:
    run(
        cfg,
        hook_event_name="PostToolUse",
        tool_name="CronCreate",
        tool_response={"id": "7aaf9d08"},
    )
    run(cfg, hook_event_name=event, **fields)
    assert _timers(cfg) == (["cron:7aaf9d08"] if kept else [])


def test_the_brief_of_a_project_session_has_the_project_line(cfg: Config) -> None:
    state = State(cfg.state_dir)
    state.put(
        f"project_summary:claude-code:{SID}",
        json.dumps({"at": time.time(), "under": 2, "root": False}),
    )
    state.close()
    out, _ = run(cfg, hook_event_name="SessionStart", source="startup")
    assert out == (
        f"{BRIEF}\n- This session is the project of 2 open sessions. Load the "
        "skill hyperspace:projects before you change, report on, or mark done "
        "this work."
    )
