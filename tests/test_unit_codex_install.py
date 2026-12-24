# vim: filetype=python
"""The install of the Hyperspace plugin into Codex, the trust of its hooks,
the hook script, and the RPC client (see "Install and trust" in "The Codex
plugin" of the harness plugins spec). The tests run `fake_codex.py`, never
the real Codex."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from websockets.sync.server import ServerConnection, unix_serve

from hyperspace_harness_codex import install, rpc
from hyperspace_harness_codex.install import Codex

TESTS = Path(__file__).resolve().parent
FAKE_CODEX = TESTS / "fake_codex.py"
SCRIPT = install.SOURCE / "hooks" / "codex-hook.sh"
SKILLS = {"followups": "followups text\n", "session-status": "status text\n"}


@pytest.fixture
def codex(tmp_path: Path) -> Codex:
    return Codex(str(FAKE_CODEX), tmp_path / "codex-home")


def calls(codex: Codex) -> list[list[str]]:
    path = codex.home / "fake-codex-calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- Stage and trust -----------------------------------------------------------------


def test_stage_writes_a_marketplace_with_the_plugin(tmp_path: Path) -> None:
    root = install.stage(tmp_path, "1.2.3+abc", "/opt/bin/hyperspace", SKILLS)
    assert root == tmp_path / "codex-plugin"
    market = json.loads((root / ".agents/plugins/marketplace.json").read_text())
    assert market["name"] == "hyperspace"
    assert market["plugins"][0]["source"] == {"source": "local", "path": "./hyperspace"}
    plugin = root / "hyperspace"
    manifest = json.loads((plugin / ".codex-plugin/plugin.json").read_text())
    assert (manifest["name"], manifest["version"]) == ("hyperspace", "1.2.3+abc")
    assert (plugin / "hooks/cli-path").read_text() == "/opt/bin/hyperspace\n"
    assert (plugin / "skills/followups/SKILL.md").read_text() == "followups text\n"
    assert (plugin / "skills/done/SKILL.md").is_file()
    assert os.access(plugin / "hooks/codex-hook.sh", os.X_OK)


def test_hooks_json_runs_the_script_for_each_event() -> None:
    body = json.loads((install.SOURCE / "hooks/hooks.json").read_text())
    assert set(body) == {"description", "hooks"}
    assert set(body["hooks"]) == {
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PermissionRequest",
        "PostToolUse",
        "Stop",
        "Interrupt",
        "PreCompact",
        "PostCompact",
        "SubagentStart",
        "SubagentStop",
        "SessionEnd",
    }
    for event, groups in body["hooks"].items():
        (group,) = groups
        (handler,) = group["hooks"]
        assert handler["command"] == 'sh "${PLUGIN_ROOT}/hooks/codex-hook.sh"'
        # Codex caps these two at 3 seconds.
        assert handler["timeout"] <= (3 if event in ("Interrupt", "SessionEnd") else 15)


def test_the_version_follows_the_files_and_the_skills() -> None:
    first = install.version("0.31.0", SKILLS)
    assert first == install.version("0.31.0", dict(SKILLS))
    assert first != install.version("0.31.0", {**SKILLS, "x": "y"})
    assert first.startswith("0.31.0+")


def test_write_trust_keeps_the_rest_of_the_file(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '# my settings\nmodel = "gpt-5.6"\n\n'
        '[hooks.state."other@x:hooks/hooks.json:stop:0:0"]\n'
        'trusted_hash = "sha256:o"  # keep\n\n'
        '[hooks.state."hyperspace@hyperspace:hooks/hooks.json:stop:0:0"]\n'
        'trusted_hash = "sha256:old"\nenabled = true\n'
    )
    config.chmod(0o640)
    install.write_trust(
        config,
        {
            "hyperspace@hyperspace:hooks/hooks.json:stop:0:0": "sha256:d1/sha256:c1",
            "hyperspace@hyperspace:hooks/hooks.json:session_start:0:0": "sha256:d2/sha256:c1",
        },
    )
    text = config.read_text()
    assert text.startswith("# my settings\nmodel = ")
    assert 'trusted_hash = "sha256:o"  # keep' in text
    body = tomllib.loads(text)
    state = body["hooks"]["state"]
    assert state["hyperspace@hyperspace:hooks/hooks.json:stop:0:0"] == {
        "trusted_hash": "sha256:d1",
        "trusted_content_hash": "sha256:c1",
        "enabled": True,
    }
    assert state["hyperspace@hyperspace:hooks/hooks.json:session_start:0:0"] == {
        "trusted_hash": "sha256:d2",
        "trusted_content_hash": "sha256:c1",
    }
    assert config.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


def test_write_trust_makes_a_config_file(tmp_path: Path) -> None:
    config = tmp_path / "home" / "config.toml"
    install.write_trust(config, {"k": "sha256:d/sha256:c"})
    assert tomllib.loads(config.read_text()) == {
        "hooks": {
            "state": {
                "k": {"trusted_hash": "sha256:d", "trusted_content_hash": "sha256:c"}
            }
        }
    }
    assert config.stat().st_mode & 0o777 == 0o600


# --- Ensure and check ----------------------------------------------------------------


def test_ensure_installs_and_trusts_the_hooks(codex: Codex, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    done = install.ensure(codex, state_dir, "0.31.0")
    want = install.version("0.31.0", install.render_skills())
    assert done == f"installed {want}; trusted 12 hooks"
    assert install.installed(codex) == install.Installed(want, True)
    assert [c[:3] for c in calls(codex)][1:3] == [
        ["plugin", "marketplace", "add"],
        ["plugin", "add", "hyperspace@hyperspace"],
    ]
    with rpc.stdio(codex.bin, codex.env()) as client:
        hooks = client.hooks_list(["/"])
    assert {h["trustStatus"] for h in hooks} == {"trusted"}
    # The same version again: nothing to install, nothing to trust.
    assert install.ensure(codex, state_dir, "0.31.0") == f"{want} is installed"
    assert install.check(codex, state_dir, "0.31.0")
    # A new client version installs again, and trusts the new hashes.
    done = install.ensure(codex, state_dir, "0.32.0")
    assert done.startswith("installed 0.32.0+") and done.endswith("trusted 12 hooks")


def test_update_reloads_the_daemon_after_writing_trust(
    daemon: tuple[Path, list[dict[str, Any]]], tmp_path: Path
) -> None:
    home, seen = daemon
    codex = Codex(str(FAKE_CODEX), home)
    assert install.check(codex, tmp_path, "0.31.0")
    seen.clear()
    assert install.check(codex, tmp_path, "0.32.0")
    assert [m["method"] for m in seen] == [
        "initialize",
        "initialized",
        "config/batchWrite",
    ]
    assert seen[-1]["params"] == {"edits": [], "reloadUserConfig": True}
    assert seen[-1]["config"] == (home / "config.toml").read_text()

    # No reload on an ordinary check of an up-to-date plugin.
    seen.clear()
    install.ensure(codex, tmp_path, "0.32.0")
    assert not seen
    # The same version can need a repair of its trust.
    config = home / "config.toml"
    saved = config.read_text()
    config.write_text("")
    assert install.ensure(codex, tmp_path, "0.32.0").endswith("trusted 12 hooks")
    assert seen[-1]["config"] == saved

    # An explicit install can retry the reload even if trust did not change.
    seen.clear()
    result = install.ensure(codex, tmp_path, "0.32.0", force=True)
    assert result.endswith("trusted 0 hooks")
    assert seen[-1]["method"] == "config/batchWrite"


def test_reload_failure_does_not_undo_the_install(
    short_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    codex = Codex(str(FAKE_CODEX), short_dir / "home")
    sock = rpc.socket_path(codex.home)
    sock.parent.mkdir(parents=True, mode=0o700)
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(sock))
    assert install.ensure(codex, short_dir, "0.31.0").endswith("trusted 12 hooks")
    assert "could not reload" in caplog.text
    assert install.trust(codex) == 0


def test_a_plugin_that_the_user_disabled_stays(codex: Codex, tmp_path: Path) -> None:
    install.ensure(codex, tmp_path, "0.31.0")
    state = json.loads((codex.home / "fake-codex.json").read_text())
    state["plugins"]["hyperspace@hyperspace"]["enabled"] = False
    (codex.home / "fake-codex.json").write_text(json.dumps(state))
    assert (
        install.ensure(codex, tmp_path, "0.32.0") == "disabled by the user; not updated"
    )
    assert not install.check(codex, tmp_path, "0.32.0")
    assert install.ensure(codex, tmp_path, "0.32.0", force=True).startswith(
        "installed "
    )


def test_check_with_no_client_does_not_install(codex: Codex) -> None:
    assert not install.check(codex, None, None)
    assert [c[:2] for c in calls(codex)] == [["plugin", "list"]]


def test_a_failure_of_codex_is_an_os_error(
    codex: Codex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_FAIL", "plugin")
    with pytest.raises(OSError, match="fake failure"):
        install.ensure(codex, tmp_path, "0.31.0")
    monkeypatch.setenv("FAKE_CODEX_FAIL", "app-server")
    with pytest.raises(OSError):
        install.ensure(codex, tmp_path, "0.31.0")
    with pytest.raises(OSError):
        install.installed(Codex(str(tmp_path / "no-codex"), codex.home))


def test_the_codex_commands_get_no_session_variables(
    codex: Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s")
    env = codex.env()
    assert env["CODEX_HOME"] == str(codex.home)
    assert "CLAUDE_CODE_SESSION_ID" not in env


# --- The hook script -----------------------------------------------------------------


def run_script(
    env: dict[str, str],
    stdin: str = '{"x": 1}',
    script: Path = SCRIPT,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(script)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        check=False,
        timeout=30,
    )


@pytest.fixture
def fake_cli(tmp_path: Path) -> Path:
    """A `hyperspace` that records its arguments and its stdin, and prints
    `FAKE_OUT`."""
    path = tmp_path / "bin" / "hyperspace"
    path.parent.mkdir()
    path.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{tmp_path}/args"\n'
        f'cat >> "{tmp_path}/stdin"\n'
        'printf "%s" "${FAKE_OUT-}"\n'
    )
    path.chmod(0o755)
    return path


def test_the_script_runs_the_cli(fake_cli: Path, tmp_path: Path) -> None:
    env = {"PATH": f"{fake_cli.parent}:/usr/bin:/bin", "FAKE_OUT": '{"a": 1}'}
    done = run_script(env)
    assert (done.returncode, done.stdout) == (0, '{"a": 1}\n')
    assert (tmp_path / "args").read_text() == "hook --harness codex\n"
    assert (tmp_path / "stdin").read_text() == '{"x": 1}'
    done = run_script(env | {"FAKE_OUT": ""})
    assert (done.returncode, done.stdout) == (0, "")


def test_the_script_uses_the_installed_cli_path(fake_cli: Path, tmp_path: Path) -> None:
    hooks = tmp_path / "plugin" / "hooks"
    hooks.mkdir(parents=True)
    script = hooks / "codex-hook.sh"
    shutil.copy(SCRIPT, script)
    env = {"PATH": "/usr/bin:/bin", "FAKE_OUT": "x"}
    (hooks / "cli-path").write_text(f"{fake_cli}\n")
    assert run_script(env, script=script).stdout == "x\n"
    # Only an absolute path.
    (hooks / "cli-path").write_text("bin/hyperspace\n")
    done = run_script(env, script=script, cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_the_script_does_not_read_the_working_directory(
    fake_cli: Path, tmp_path: Path
) -> None:
    """The hook runs in the workspace, which can be a repository that is
    not trusted."""
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "cli-path").write_text(f"{fake_cli}\n")
    env = {"PATH": "/usr/bin:/bin", "PLUGIN_ROOT": ".", "FAKE_OUT": "x"}
    done = run_script(env, cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert not (tmp_path / "args").exists()


# --- RPC -----------------------------------------------------------------------------


def test_stdio_errors(codex: Codex, tmp_path: Path) -> None:
    with (
        rpc.stdio(codex.bin, codex.env()) as client,
        pytest.raises(rpc.RpcError, match="no method"),
    ):
        client.request("thread/read", {"threadId": "x"})
    with pytest.raises(rpc.RpcError):
        rpc.stdio(str(tmp_path / "no-codex"), {})
    script = tmp_path / "silent"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    path_env = {"PATH": "/usr/bin:/bin"}
    slow = rpc._Stdio([str(script)], path_env)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(rpc.RpcError, match="no reply"):
        rpc.Client(slow, timeout=0.5)
    quits = tmp_path / "quits"
    quits.write_text("#!/bin/sh\nexit 0\n")
    quits.chmod(0o755)
    with pytest.raises(rpc.RpcError, match="exited"):
        rpc.stdio(str(quits), {})


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A directory with a short path: the path of a Unix socket has at most
    107 bytes."""
    path = Path(tempfile.mkdtemp(prefix="hs-codex-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def daemon(short_dir: Path) -> Iterator[tuple[Path, list[dict[str, Any]]]]:
    """A WebSocket JSON-RPC server on the control socket of a Codex home,
    as the daemon has (X-7). It records each request."""
    home = short_dir / "h"
    sock = rpc.socket_path(home)
    sock.parent.mkdir(parents=True, mode=0o700)
    seen: list[dict[str, Any]] = []

    def handler(ws: ServerConnection) -> None:
        for raw in ws:
            message = json.loads(raw)
            if message["method"] == "config/batchWrite":
                message["config"] = (home / "config.toml").read_text()
            seen.append(message)
            if "id" not in message:
                continue
            ws.send(json.dumps({"method": "thread/status/changed", "params": {}}))
            if message["method"] == "thread/read":
                result = {
                    "thread": {
                        "id": message["params"]["threadId"],
                        "status": {"type": "idle"},
                    }
                }
            else:
                result = {}
            ws.send(json.dumps({"id": message["id"], "result": result}))

    with unix_serve(handler, str(sock)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield home, seen
        server.shutdown()
    thread.join(5)


def test_socket_client(daemon: tuple[Path, list[dict[str, Any]]]) -> None:
    home, seen = daemon
    with rpc.connect(home) as client:
        found = client.thread_read("t1")
        client.turn_start("t1", "hello")
        client.thread_resume("t1", "/w")
    assert found["thread"]["status"] == {"type": "idle"}
    assert [m["method"] for m in seen] == [
        "initialize",
        "initialized",
        "thread/read",
        "turn/start",
        "thread/resume",
    ]
    assert seen[3]["params"] == {
        "threadId": "t1",
        "input": [{"type": "text", "text": "hello"}],
    }
    assert seen[4]["params"] == {"threadId": "t1", "cwd": "/w", "excludeTurns": True}
    # A name that does not set the originator of the daemon's threads.
    assert seen[0]["params"]["clientInfo"]["name"] == "codex_app_server_daemon"


def test_the_control_socket_can_be_a_symlink(short_dir: Path) -> None:
    """Codex 0.177.4 makes the control socket a symlink to a socket in
    `/tmp/codex-daemon-<uid>/`. The check follows it, and checks the
    directory of the target too."""
    home = short_dir / "h"
    link = rpc.socket_path(home)
    link.parent.mkdir(parents=True, mode=0o700)
    run = short_dir / "run"
    run.mkdir(mode=0o700)
    target = run / "s"
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(target))
        link.symlink_to(target)
        assert rpc.check_owner(link) == target
        run.chmod(0o777)
        with pytest.raises(rpc.RpcError, match="other users can write"):
            rpc.check_owner(link)
        run.chmod(0o700)
        target.unlink()
        target.write_text("x")
        with pytest.raises(rpc.RpcError, match="not a socket"):
            rpc.check_owner(link)


def test_the_socket_must_be_the_users_own(
    daemon: tuple[Path, list[dict[str, Any]]],
) -> None:
    home, _ = daemon
    sock = rpc.socket_path(home)
    sock.parent.chmod(0o770)
    with pytest.raises(rpc.RpcError, match="other users can write"):
        rpc.connect(home)
    sock.parent.chmod(0o700)
    sock.chmod(0o777)
    with pytest.raises(rpc.RpcError, match="other users can write"):
        rpc.connect(home)


def test_a_socket_path_that_is_not_a_socket(tmp_path: Path) -> None:
    path = rpc.socket_path(tmp_path)
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_text("x")
    path.chmod(0o600)
    with pytest.raises(rpc.RpcError, match="not a socket"):
        rpc.check_owner(path)
    with pytest.raises(rpc.RpcError):
        rpc.check_owner(tmp_path / "none" / "x.sock")
