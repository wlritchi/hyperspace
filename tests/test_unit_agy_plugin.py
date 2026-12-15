# vim: filetype=python
"""The Hyperspace plugin of agy: the hook script, the plugin files, the
install, the hook actions, the agy status transitions, and the idle stop of
the agy driver. See the agy plugin spec."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest

from hyperspace_client import cli, hook_core, launch_common, projects, registry
from hyperspace_client.builtin.agy import hooks as agy_hooks
from hyperspace_client.builtin.agy import install as agy_install
from hyperspace_client.builtin.agy import turns as agy_turns
from hyperspace_client.builtin.agy.adapter import LOG, Agy
from hyperspace_client.builtin.agy.driver import AgyDriver, Live
from hyperspace_client.builtin.agy.plugin import VOCABULARY as AGY_VOCABULARY
from hyperspace_client.builtin.agy.status import agy_transition
from hyperspace_client.config import Config, load
from hyperspace_client.harness_api import Tmux, TmuxError, process_start
from hyperspace_client.hook_core import session_brief
from hyperspace_client.state import State
from hyperspace_client.status import Known
from hyperspace_client.sync import Context

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = (
    ROOT / "client" / "src" / "hyperspace_client" / "builtin" / "agy" / "agy_plugin"
)
SHARED = ROOT / "plugin" / "hyperspace" / "skills"
SCRIPT = PLUGIN / "hooks" / "agy-hook.sh"
FAKE_AGY = ROOT / "tests" / "fake_agy.py"
SID = "4444bddc-7a7d-4e46-babf-0af101212e59"
SUB = "29d5a2b4-d07d-45ab-9ff9-e8c3db843099"

FAKE_CLI = """#!{python}
import json, os, sys
stdin = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}) + "\\n")
sys.stdout.write(os.environ.get("FAKE_OUT", '{{"injectSteps": []}}'))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


# --- The hook script ---------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "hyperspace"
    fake.write_text(FAKE_CLI.format(python=sys.executable))
    fake.chmod(0o755)
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "ANTIGRAVITY_CONVERSATION_ID": SID,
    }


def hook(
    event: str,
    payload: dict[str, Any] | str,
    env: dict[str, str],
    script: Path = SCRIPT,
    cwd: Path = PLUGIN,
) -> subprocess.CompletedProcess[str]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        ["sh", str(script), event],
        input=text,
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        check=False,
        timeout=30,
    )


def calls(env: dict[str, str]) -> list[dict[str, Any]]:
    path = Path(env["FAKE_LOG"])
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines()]


@pytest.mark.parametrize(
    "text", ['{"invocationNum":3,"x":1}', '{"invocationNum": 12, "x": 1}']
)
def test_script_skips_later_model_calls(env: dict[str, str], text: str) -> None:
    done = hook("PreInvocation", text, env)
    assert (done.returncode, done.stdout) == (0, "{}\n")
    assert calls(env) == []


def test_script_runs_the_cli_for_a_notice(env: dict[str, str]) -> None:
    flags = Path(env["XDG_STATE_HOME"]) / "hyperspace" / "notify"
    flags.mkdir(parents=True)
    (flags / SID).touch()
    done = hook("PreInvocation", {"invocationNum": 2}, env)
    assert done.stdout == '{"injectSteps": []}\n'
    [call] = calls(env)
    assert call["argv"] == ["hook", "--harness", "agy"]
    assert json.loads(call["stdin"]) == {"invocationNum": 2}


@pytest.mark.parametrize("payload", [{"invocationNum": 0}, {"initialNumSteps": 4}])
def test_script_runs_the_cli_at_a_turn_start(
    env: dict[str, str], payload: dict[str, Any]
) -> None:
    hook("PreInvocation", payload, env)
    assert len(calls(env)) == 1


def test_script_prints_nothing_for_pre_tool_use(env: dict[str, str]) -> None:
    # agy reads `{}` as a deny of the tool call.
    for extra in ({}, {"FAKE_EXIT": "1", "FAKE_OUT": "{}"}):
        done = hook("PreToolUse", {"toolCall": {"name": "ask_question"}}, env | extra)
        assert (done.returncode, done.stdout) == (0, "")
    assert len(calls(env)) == 2


def test_script_falls_back_to_an_empty_object(
    env: dict[str, str], tmp_path: Path
) -> None:
    done = hook("Stop", {}, env | {"FAKE_OUT": ""})
    assert done.stdout == "{}\n"
    done = hook("Stop", {}, env | {"PATH": "/usr/bin:/bin"})
    assert (done.returncode, done.stdout, done.stderr) == (0, "{}\n", "")


def test_script_uses_the_installed_cli_path(
    env: dict[str, str], tmp_path: Path
) -> None:
    root = tmp_path / "plugin"
    (root / "hooks").mkdir(parents=True)
    script = root / "hooks" / "agy-hook.sh"
    shutil.copy(SCRIPT, script)
    (root / "hooks" / "cli-path").write_text(
        str(tmp_path / "bin" / "hyperspace") + "\n"
    )
    env = env | {"PATH": "/usr/bin:/bin"}
    # agy runs `sh ./hooks/agy-hook.sh` in the plugin root.
    done = hook("Stop", {}, env, script=Path("hooks/agy-hook.sh"), cwd=root)
    assert done.stdout == '{"injectSteps": []}\n'
    done = hook("Stop", {}, env, script=script, cwd=tmp_path)
    assert done.stdout == '{"injectSteps": []}\n'
    assert len(calls(env)) == 2
    # Only an absolute path.
    (root / "hooks" / "cli-path").write_text("bin/hyperspace\n")
    done = hook("Stop", {}, env, script=script, cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "{}\n", "")
    assert len(calls(env)) == 2


def test_script_does_not_read_the_working_directory(
    env: dict[str, str], tmp_path: Path
) -> None:
    """A file in the working directory could name a program that is not
    trusted."""
    work = tmp_path / "work"
    (work / "hooks").mkdir(parents=True)
    (work / "hooks" / "cli-path").write_text(
        str(tmp_path / "bin" / "hyperspace") + "\n"
    )
    env = env | {"PATH": "/usr/bin:/bin"}
    for extra in ({}, {"PLUGIN_ROOT": "."}, {"PLUGIN_ROOT": str(work)}):
        done = hook("Stop", {}, env | extra, cwd=work)
        assert (done.returncode, done.stdout, done.stderr) == (0, "{}\n", "")
    assert calls(env) == []


def test_script_takes_a_cli_with_arguments(env: dict[str, str], tmp_path: Path) -> None:
    fake = tmp_path / "bin" / "hyperspace"
    hook("Stop", {}, env | {"PATH": "/usr/bin:/bin", "HYPERSPACE_CLI": f"{fake} -v"})
    assert calls(env)[0]["argv"] == ["-v", "hook", "--harness", "agy"]


# --- The plugin files ----------------------------------------------------------------


def test_hooks_json() -> None:
    body = json.loads((PLUGIN / "hooks.json").read_text())["hyperspace"]
    assert set(body) == {
        "SessionStart",
        "PreInvocation",
        "PreToolUse",
        "PostToolUse",
        "Stop",
    }
    for event in ("PreToolUse", "PostToolUse"):
        [group] = body[event]
        assert group["matcher"] == "ask_question"
        [handler] = group["hooks"]
        assert handler["command"] == f"sh ./hooks/agy-hook.sh {event}"
    for event in ("SessionStart", "PreInvocation", "Stop"):
        [handler] = body[event]
        assert handler["command"] == f"sh ./hooks/agy-hook.sh {event}"


def test_shared_skills_are_links_to_the_claude_code_plugin() -> None:
    for name in ("followups", "projects", "session-overview", "session-status"):
        link = PLUGIN / "skills" / name
        assert link.is_symlink()
        assert link.resolve() == (SHARED / name).resolve()
        assert (link / "SKILL.md").is_file()


def test_done_skill_is_only_for_the_user() -> None:
    text = (PLUGIN / "skills" / "done" / "SKILL.md").read_text()
    _, front, body = text.split("---\n", 2)
    assert "name: done\n" in front
    assert "disable-model-invocation: true\n" in front
    assert "hyperspace done --by-user" in body
    assert "/hyperspace:done" in body
    assert "BypassSandbox: true" in body


def test_the_agy_brief_names_skills_of_the_plugin() -> None:
    brief = session_brief(AGY_VOCABULARY, SID)
    assert SID in brief
    assert "ask_question" in brief
    assert "AskUserQuestion" not in brief
    assert "BypassSandbox: true" in brief
    for name in ("followups", "session-status"):
        assert f"hyperspace:{name}" in brief
        assert (PLUGIN / "skills" / name / "SKILL.md").is_file()
    for name in ("followups", "projects", "session-overview", "session-status"):
        text = (PLUGIN / "skills" / name / "SKILL.md").read_text()
        assert "BypassSandbox: true" in text
    followups = (PLUGIN / "skills" / "followups" / "SKILL.md").read_text()
    assert "--stdin" in followups
    assert "$(cat" not in followups


# --- Install ---------------------------------------------------------------------------


def test_version_follows_the_files(tmp_path: Path) -> None:
    source = tmp_path / "p"
    (source / "hooks").mkdir(parents=True)
    (source / "hooks" / "a").write_text("1")
    first = agy_install.version("0.31.0", source)
    assert first.startswith("0.31.0+")
    assert agy_install.version("0.31.0", source) == first
    (source / "hooks" / "a").write_text("2")
    assert agy_install.version("0.31.0", source) != first
    assert agy_install.version("0.31.1.dev2+gabc", source).startswith(
        "0.31.1.dev2+gabc."
    )


def test_stage_copies_the_files_behind_the_links(tmp_path: Path) -> None:
    dest = agy_install.stage(tmp_path, "0.31.0+abc", "/opt/bin/hyperspace")
    assert dest == tmp_path / "agy-plugin" / "hyperspace"
    manifest = json.loads((dest / ".antigravity-plugin" / "plugin.json").read_text())
    assert (manifest["name"], manifest["version"]) == ("hyperspace", "0.31.0+abc")
    assert (dest / "hooks" / "cli-path").read_text() == "/opt/bin/hyperspace\n"
    skill = dest / "skills" / "followups"
    assert not skill.is_symlink()
    assert (skill / "SKILL.md").read_text() == (
        SHARED / "followups" / "SKILL.md"
    ).read_text()
    assert os.access(dest / "hooks" / "agy-hook.sh", os.X_OK)
    assert (tmp_path / "agy-plugin").stat().st_mode & 0o777 == 0o700
    # The source keeps its placeholder version.
    source = json.loads((PLUGIN / ".antigravity-plugin" / "plugin.json").read_text())
    assert source["version"] == "0.0.0"


def test_ensure_installs_and_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(data))
    agy = str(FAKE_AGY)
    state = tmp_path / "state"
    assert agy_install.installed(agy) is None
    done = agy_install.ensure(agy, state, "0.31.0")
    assert done.startswith("installed 0.31.0+")
    found = agy_install.installed(agy)
    assert found is not None and found.enabled
    assert agy_install.ensure(agy, state, "0.31.0").endswith(" is installed")
    assert agy_install.ensure(agy, state, "0.32.0").startswith("installed 0.32.0+")
    # A plugin that the user disabled is not updated, except by hand.
    plugins = json.loads((data / "plugins.json").read_text())
    plugins[0]["enabled"] = False
    (data / "plugins.json").write_text(json.dumps(plugins))
    assert (
        agy_install.ensure(agy, state, "0.33.0") == "disabled by the user; not updated"
    )
    assert agy_install.ensure(agy, state, "0.33.0", force=True).startswith("installed ")


def test_installed_raises_when_agy_fails(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        agy_install.installed(str(tmp_path / "no-agy"))


# --- The adapter ---------------------------------------------------------------------


def step(
    index: int, kind: str, content: str = "", source: str = "MODEL"
) -> dict[str, Any]:
    return {
        "step_index": index,
        "source": source,
        "type": kind,
        "status": "DONE",
        "created_at": f"2026-12-11T17:00:{index:02d}Z",
        "content": content,
    }


def write_log(data: Path, sid: str, steps: list[dict[str, Any]]) -> Path:
    log = data / "brain" / sid / ".system_generated" / "logs" / LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(s) + "\n" for s in steps))
    (data / "conversations").mkdir(exist_ok=True)
    (data / "conversations" / f"{sid}.db").write_bytes(b"")
    return log


TURNS = [
    step(0, "USER_INPUT", "<USER_REQUEST>\nhi\n</USER_REQUEST>", "USER_EXPLICIT"),
    step(1, "SYSTEM_MESSAGE", "brief", "SYSTEM_SDK"),
    step(2, "PLANNER_RESPONSE", "Hello."),
    step(3, "USER_INPUT", "<USER_REQUEST>\nrun ls\n</USER_REQUEST>", "USER_EXPLICIT"),
    step(4, "PLANNER_RESPONSE", ""),
    step(5, "GENERIC", "output"),
    step(6, "PLANNER_RESPONSE", "Done: two files."),
]


def test_user_prompt_at(tmp_path: Path) -> None:
    log = write_log(tmp_path, SID, TURNS)
    assert Agy.user_prompt_at(log, 0)
    assert Agy.user_prompt_at(log, 3)
    # A task or a message: the last step is the model's last response.
    assert not Agy.user_prompt_at(log, 6)
    assert not Agy.user_prompt_at(log, 1)
    # A step that is not in the log yet.
    assert not Agy.user_prompt_at(log, 7)
    assert not Agy.user_prompt_at(log, -1)
    assert not Agy.user_prompt_at(tmp_path / "missing", 0)


def test_excerpt(tmp_path: Path) -> None:
    log = write_log(tmp_path, SID, TURNS)
    assert Agy.excerpt(log) == "Done: two files."
    log = write_log(tmp_path, SID, TURNS[:4])
    assert Agy.excerpt(log) is None
    log = write_log(tmp_path, SID, [*TURNS, step(7, "PLANNER_RESPONSE", "x" * 5000)])
    excerpt = Agy.excerpt(log)
    assert excerpt is not None and len(excerpt) == 1000 and excerpt.endswith("…")


def test_process_start() -> None:
    assert process_start(os.getpid())
    assert process_start(2**22 + 12345) == ""


# --- Transitions -----------------------------------------------------------------------


def want(
    event: str, known: Known, user: bool = False, **payload: Any
) -> dict[str, Any] | None:
    return agy_transition(event, payload, known, user)


def test_turn_start() -> None:
    assert want("PreInvocation", Known(None, None)) == {
        "status": "working",
        "source_kind": "hook",
        "explicit": False,
    }
    assert want("PreInvocation", Known("working", None)) is None
    assert want("PreInvocation", Known("ready", "idle"))["status"] == "working"  # pyright: ignore[reportOptionalSubscript]
    # Only a prompt of the user reopens a done session.
    assert want("PreInvocation", Known("done", None)) is None
    reopen = want("PreInvocation", Known("done", None), user=True)
    assert reopen is not None
    assert (reopen["status"], reopen["explicit"], reopen["source_kind"]) == (
        "working",
        True,
        "user",
    )


def test_questions_and_stop() -> None:
    asked = want("PreToolUse", Known("working", None))
    assert asked is not None and (asked["status"], asked["reason"]) == (
        "ready",
        "asked",
    )
    answered = want("PostToolUse", Known("ready", "asked"))
    assert answered is not None and answered["status"] == "working"
    assert want("PostToolUse", Known("ready", "idle")) is None
    idle = want("Stop", Known("working", None), fullyIdle=True)
    assert idle is not None and (idle["status"], idle["reason"]) == ("ready", "idle")
    assert idle["_excerpt"]
    busy = want("Stop", Known("working", None), fullyIdle=False)
    assert busy is not None and (busy["status"], busy["wake"]) == ("waiting", "local")
    for event in ("PreToolUse", "PostToolUse", "Stop"):
        assert want(event, Known("done", None)) is None
    declared = {"status": "waiting", "wake": "message", "explicit": True}
    assert want("Stop", Known("working", None, declared, explicit=True)) is None
    assert want("Stop", Known("ready", "asked", declared)) == declared


# --- Hook actions ----------------------------------------------------------------------


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(host="laptop", state_dir=tmp_path / "state")


def payload(data: Path, event: str, sid: str = SID, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "conversationId": sid,
        "rootConversationId": SID,
        "transcriptPath": str(
            data / "brain" / sid / ".system_generated" / "logs" / LOG
        ),
        "workspacePaths": ["/w"],
        "cwd": "/w",
        "hookEventName": event,
        "modelName": "gemini-4-neon-low",
        "lastUserInput": "hi",
    }
    body.update(extra)
    return body


def act(cfg: Config, body: dict[str, Any]) -> tuple[str, list[list[str]]]:
    started: list[list[str]] = []
    return agy_hooks.handle(body, cfg, start=started.append), started


def wanted(cfg: Config) -> dict[str, Any] | None:
    state = State(cfg.state_dir)
    try:
        queued = state.wanted_status("agy", SID)
        return queued[0] if queued else None
    finally:
        state.close()


def injected(out: str) -> str:
    [step] = json.loads(out)["injectSteps"]
    return step["systemMessage"]["systemMessage"]


def test_subagent_hooks_do_nothing(cfg: Config, tmp_path: Path) -> None:
    write_log(tmp_path, SUB, TURNS[:1])
    for event in ("SessionStart", "PreInvocation", "Stop"):
        out, started = act(cfg, payload(tmp_path, event, sid=SUB))
        assert (out, started) == ("", [])
    assert wanted(cfg) is None


def test_session_start_gives_the_brief_once(cfg: Config, tmp_path: Path) -> None:
    log = write_log(tmp_path, SID, TURNS[:1])
    out, started = act(cfg, payload(tmp_path, "SessionStart"))
    assert injected(out) == session_brief(AGY_VOCABULARY, SID)
    assert [
        "--quiet",
        "sync",
        "--checkpoint",
        "--transcript",
        str(log),
        "--event",
        "SessionStart",
        "--unlock",
    ] in started
    assert [
        "--quiet",
        "launcher",
        "--if-absent",
        "--harness",
        "agy",
        "--unlock",
    ] in started
    assert any(a[:3] == ["--quiet", "sync", "--all"] for a in started)
    # The turn start of the same prompt, in the same process.
    out, started = act(
        cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=1)
    )
    assert out == ""
    assert wanted(cfg) is not None and wanted(cfg)["status"] == "working"  # pyright: ignore[reportOptionalSubscript]
    assert started == [
        [
            "--quiet",
            "sync",
            "--checkpoint",
            "--transcript",
            str(log),
            "--event",
            "PreInvocation",
        ]
    ]


def test_session_start_claims_the_project_of_the_process(
    cfg: Config, tmp_path: Path
) -> None:
    """The project that the user selected in `attach --new` for the agy
    process goes to its first conversation, before the first sync."""
    write_log(tmp_path, SID, TURNS[:1])
    # With no presence lock, the hook takes its parent as the agy process.
    pid = os.getppid()
    state = State(cfg.state_dir)
    try:
        projects.save_process_project(state, "agy", pid, process_start(pid), "p1")
    finally:
        state.close()
    act(cfg, payload(tmp_path, "SessionStart"))
    state = State(cfg.state_dir)
    try:
        saved = state.get(f"launch_project:agy:{SID}")
        assert saved is not None and json.loads(saved)["project"] == "p1"
        assert state.items("process_project:") == []
    finally:
        state.close()


def test_first_turn_of_a_process_gets_the_brief(cfg: Config, tmp_path: Path) -> None:
    write_log(tmp_path, SID, TURNS[:4])
    state = State(cfg.state_dir)
    state.add_notice("agy", SID, "lease", "a lease notice")
    state.close()
    out, started = act(
        cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=4)
    )
    text = injected(out)
    assert text.startswith(session_brief(AGY_VOCABULARY, SID))
    assert text.endswith("a lease notice")
    assert [
        "--quiet",
        "launcher",
        "--if-absent",
        "--harness",
        "agy",
        "--unlock",
    ] in started
    out, _ = act(
        cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=4)
    )
    assert out == ""


def test_the_resume_check_blocks_the_first_turn(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_log(tmp_path, SID, TURNS[:4])
    cfg.url, cfg.token = "http://127.0.0.1:9", "t"

    def check(ctx: Context, session: Any) -> dict[str, str]:
        return {"decision": "block", "reason": "[hyperspace] elsewhere"}

    monkeypatch.setattr(hook_core, "check_resume", check)
    out, started = act(
        cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=4)
    )
    assert json.loads(out) == {
        "injectSteps": [{"errorMessage": {"userMessage": "[hyperspace] elsewhere"}}],
        "terminationBehavior": "terminate",
    }
    assert started == []
    assert wanted(cfg) is None


def test_a_done_session_reopens_only_for_the_user(cfg: Config, tmp_path: Path) -> None:
    state = State(cfg.state_dir)
    record = state.session("agy", SID)
    state.save_status(
        "agy",
        SID,
        {"seq": 4, "status": "done", "explicit": True, "note": "shipped"},
        None,
    )
    state.put(f"agy-brief:{SID}", f"{os.getppid()}:{process_start(os.getppid())}")
    state.close()
    del record
    # A task turn: the last step is the model's response.
    write_log(tmp_path, SID, TURNS)
    out, _ = act(
        cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=7)
    )
    assert wanted(cfg) is None
    # A prompt of the user.
    write_log(tmp_path, SID, [*TURNS, step(7, "USER_INPUT", "go on", "USER_EXPLICIT")])
    out, _ = act(
        cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=8)
    )
    queued = wanted(cfg)
    assert queued is not None and (queued["status"], queued["explicit"]) == (
        "working",
        True,
    )
    assert "reopened" in injected(out)


def test_questions_stop_and_the_turn_record(cfg: Config, tmp_path: Path) -> None:
    write_log(tmp_path, SID, TURNS[:4])
    state = State(cfg.state_dir)
    state.put(f"agy-brief:{SID}", f"{os.getppid()}:{process_start(os.getppid())}")
    state.close()
    act(cfg, payload(tmp_path, "PreInvocation", invocationNum=0, initialNumSteps=4))
    ask: dict[str, Any] = {"id": "c1", "name": "ask_question", "args": {}}
    out, started = act(cfg, payload(tmp_path, "PreToolUse", toolCall=ask))
    assert out == ""
    # A sync sends the status now, not at the next tick of the launcher.
    assert [a[:3] for a in started] == [["--quiet", "sync", "--checkpoint"]]
    assert wanted(cfg)["reason"] == "asked"  # pyright: ignore[reportOptionalSubscript]
    state = State(cfg.state_dir)
    turn = agy_turns.load(state, SID)
    state.close()
    assert turn is not None and turn.running and turn.asked is not None
    # The hook's parent process is the agy process.
    assert turn.of(os.getppid(), process_start(os.getppid()))
    _, started = act(
        cfg, payload(tmp_path, "PostToolUse", toolCall=ask, result="A1: B")
    )
    assert [a[:3] for a in started] == [["--quiet", "sync", "--checkpoint"]]
    assert wanted(cfg)["status"] == "working"  # pyright: ignore[reportOptionalSubscript]
    out, started = act(
        cfg, payload(tmp_path, "PreToolUse", toolCall={"name": "run_command"})
    )
    assert (out, started) == ("", [])
    assert wanted(cfg)["status"] == "working"  # pyright: ignore[reportOptionalSubscript]
    out, started = act(
        cfg,
        payload(tmp_path, "Stop", fullyIdle=False, terminationReason="NO_TOOL_CALL"),
    )
    assert out == ""
    assert started[0][:3] == ["--quiet", "sync", "--checkpoint"]
    assert (wanted(cfg)["status"], wanted(cfg)["wake"]) == ("waiting", "local")  # pyright: ignore[reportOptionalSubscript]
    state = State(cfg.state_dir)
    turn = agy_turns.load(state, SID)
    state.close()
    assert turn is not None and not turn.running and not turn.fully_idle
    assert turn.ended is not None and turn.asked is None


def test_notices_during_a_turn(cfg: Config, tmp_path: Path) -> None:
    write_log(tmp_path, SID, TURNS[:4])
    out, _ = act(cfg, payload(tmp_path, "PreInvocation", invocationNum=3))
    assert out == ""
    state = State(cfg.state_dir)
    state.add_notice("agy", SID, "status", "[hyperspace] marked done")
    state.close()
    out, started = act(cfg, payload(tmp_path, "PreInvocation", invocationNum=3))
    assert injected(out) == "[hyperspace] marked done"
    assert started == []


def test_cli_hook_harness_option(cfg: Config) -> None:
    args = cli.build_parser().parse_args(["hook", "--harness", "agy"])
    assert args.harness == "agy"
    assert cli.build_parser().parse_args(["hook"]).harness == "claude-code"


def test_launch_runs_in_the_callers_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    args = cli.build_parser().parse_args(["launch", "do it"])
    assert args.harness is None
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", SID)
    assert cli.current_harness() == "agy"


def test_agy_plugin_settings(tmp_path: Path) -> None:
    def agy(cfg: Config) -> tuple[int, bool]:
        found = cfg.harness_settings(registry.get("agy"))
        return found["idle_stop_minutes"], found["plugin"]

    cfg = load(env={}, path=tmp_path / "none.toml")
    assert agy(cfg) == (10, True)
    path = tmp_path / "config.toml"
    path.write_text("agy_idle_stop_minutes = 0\nagy_plugin = false\n")
    cfg = load(env={}, path=path)
    assert agy(cfg) == (0, False)
    cfg = load(
        env={"HYPERSPACE_AGY_IDLE_STOP_MINUTES": "30", "HYPERSPACE_AGY_PLUGIN": "true"},
        path=path,
    )
    assert agy(cfg) == (30, True)


# --- Idle stop -------------------------------------------------------------------------


class FakeApi:
    def __init__(self, status: dict[str, Any] | None) -> None:
        self.status = status
        self.reads = 0

    def state(self, harness: str, sid: str) -> dict[str, Any]:
        self.reads += 1
        return {"status": self.status} if self.status else {}

    def has_capability(self, name: str) -> bool:
        return True


class FakeTmux(Tmux):
    def __init__(self) -> None:
        super().__init__(Path("/dev/null"))
        self.attached: set[str] = set()
        self.killed: list[str] = []

    def clients(self) -> set[str]:
        return set(self.attached)

    def kill(self, name: str) -> None:
        self.killed.append(name)


@pytest.fixture
def driver(tmp_path: Path) -> AgyDriver:
    state = State(tmp_path / "state")
    api = FakeApi({"seq": 3, "status": "ready", "reason": "idle"})
    ctx = Context(cast(Any, api), state, Agy(tmp_path / "data"), "laptop")
    return AgyDriver(ctx, Agy(tmp_path / "data"), FakeTmux(), 60, wall=lambda: 10_000.0)


def record_turn(driver: AgyDriver, **fields: Any) -> None:
    pid = os.getpid()
    turn = agy_turns.Turn(pid, process_start(pid), **fields)
    agy_turns.save(driver.ctx.state, SID, turn)


def stop(driver: AgyDriver) -> list[str]:
    tmux = cast(FakeTmux, driver.tmux)
    driver.stop_idle({SID: Live(os.getpid(), True, f"agy-{SID}")})
    return tmux.killed


def test_idle_stop_of_a_ready_session(driver: AgyDriver) -> None:
    record_turn(driver, ended=10_000.0 - 599)
    assert stop(driver) == []
    record_turn(driver, ended=10_000.0 - 601)
    assert stop(driver) == [f"agy-{SID}"]


def test_no_stop_while_attached_running_or_busy(driver: AgyDriver) -> None:
    cast(FakeTmux, driver.tmux).attached = {f"agy-{SID}"}
    record_turn(driver, ended=1.0)
    assert stop(driver) == []
    cast(FakeTmux, driver.tmux).attached = set()
    record_turn(driver, running=True)
    assert stop(driver) == []
    record_turn(driver, ended=1.0, fully_idle=False)
    assert stop(driver) == []
    # A process in a terminal of the user.
    record_turn(driver, ended=1.0)
    driver.stop_idle({SID: Live(os.getpid(), False, None)})
    assert cast(FakeTmux, driver.tmux).killed == []


def test_an_open_question_is_idle(driver: AgyDriver) -> None:
    record_turn(driver, running=True, asked=1.0)
    assert stop(driver) == [f"agy-{SID}"]


def test_stop_times_by_status(driver: AgyDriver) -> None:
    api = cast(FakeApi, driver.ctx.api)
    api.status = {"seq": 3, "status": "done", "explicit": True}
    record_turn(driver, ended=10_000.0 - 130)
    assert stop(driver) == [f"agy-{SID}"]
    driver.tmux = FakeTmux()
    driver.idle_stop = 0
    api.status = {"seq": 4, "status": "ready", "reason": "idle"}
    record_turn(driver, ended=1.0)
    assert stop(driver) == []
    driver.idle_stop = 600
    for status in (
        {"seq": 5, "status": "working"},
        {"seq": 6, "status": "waiting", "wake": "local"},
        {"seq": 7, "status": "waiting", "wake": "message"},
    ):
        api.status = status
        driver.core._idle_checked.clear()  # pyright: ignore[reportPrivateUsage]
        assert stop(driver) == []
    driver.stay = True
    driver.core._idle_checked.clear()  # pyright: ignore[reportPrivateUsage]
    assert stop(driver) == [f"agy-{SID}"]


def test_a_process_with_no_turn_record(driver: AgyDriver) -> None:
    # Idle since its start, but only if the plugin's hooks run.
    assert stop(driver) == []
    driver.plugin_active = True
    driver.wall = lambda: time.time() + 3600
    assert stop(driver) == [f"agy-{SID}"]


def test_the_status_read_is_cached(driver: AgyDriver) -> None:
    api = cast(FakeApi, driver.ctx.api)
    api.status = {"seq": 3, "status": "working"}
    record_turn(driver, ended=1.0)
    stop(driver)
    stop(driver)
    assert api.reads == 1


def test_a_tmux_error_does_not_stop_the_tick(driver: AgyDriver) -> None:
    def fail() -> set[str]:
        raise TmuxError("tmux list-clients: timed out")

    record_turn(driver, ended=1.0)
    driver.tmux.clients = fail  # type: ignore[method-assign]
    assert stop(driver) == []


@pytest.mark.parametrize(
    "argv", [["harness", "install", "agy"], ["agy-plugin", "install"]]
)
def test_harness_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """`hyperspace harness install agy` and its alias
    `hyperspace agy-plugin install`."""
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(launch_common, "installed_version", lambda: "0.31.0")
    args = cli.build_parser().parse_args(argv)
    cfg = load(env={"HYPERSPACE_AGY": str(FAKE_AGY)}, path=tmp_path / "none.toml")
    cfg.state_dir = tmp_path / "state"
    assert args.func(args, cfg) == 0
    assert capsys.readouterr().out.startswith("agy plugin: installed 0.31.0+")
    found = agy_install.installed(str(FAKE_AGY))
    assert found is not None and found.enabled
