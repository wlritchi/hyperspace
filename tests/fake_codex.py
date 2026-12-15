#!/usr/bin/env python3
# vim: filetype=python
"""A fake `codex` for the tests of the Codex plugin. It never runs a model.
It keeps its state in `fake-codex.json` of `$CODEX_HOME`, and follows what
Codex 0.177.4 does (see "Facts about Codex" in the harness plugins spec):

- `codex plugin marketplace add <dir>`: reads the marketplace manifest of
  `<dir>`, and saves its name and directory.
- `codex plugin add <plugin>@<marketplace>`: copies the plugin directory to
  `$CODEX_HOME/plugins/cache/<marketplace>/<plugin>/<version>/`, and marks
  it installed and enabled.
- `codex plugin list --json --marketplace <name>`: the installed plugins.
- `codex app-server`: JSON-RPC on stdin and stdout, one message a line.
  `initialize` must come first. `hooks/list` gives the hooks of the
  installed plugins, with their trust from `config.toml`.
- `codex app-server daemon start` and `stop`: start or stop
  `fake_codex_daemon.py` with the Python of `FAKE_CODEX_PYTHON`, and print
  the JSON line of Codex.

`FAKE_CODEX_FAIL` names a subcommand (`plugin`, `app-server`) that fails.
"""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
STATE = HOME / "fake-codex.json"
_SNAKE = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "user_prompt_submit",
    "PreToolUse": "pre_tool_use",
    "PermissionRequest": "permission_request",
    "PostToolUse": "post_tool_use",
    "Stop": "stop",
    "Interrupt": "interrupt",
    "PreCompact": "pre_compact",
    "PostCompact": "post_compact",
    "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop",
    "SessionEnd": "session_end",
}


def load() -> dict[str, Any]:
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"marketplaces": {}, "plugins": {}}


def save(state: dict[str, Any]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2))


def log_call(args: list[str]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "fake-codex-calls.jsonl", "a") as f:
        f.write(json.dumps(args) + "\n")


def plugin(args: list[str]) -> int:
    state = load()
    if args[:2] == ["marketplace", "add"]:
        root = Path(args[2]).resolve()
        manifest = json.loads((root / ".agents/plugins/marketplace.json").read_text())
        name = manifest["name"]
        known = state["marketplaces"].get(name)
        if known is not None and known != str(root):
            print(f"marketplace '{name}' is already added from a different source")
            return 1
        state["marketplaces"][name] = str(root)
        save(state)
        return 0
    if args[:1] == ["add"]:
        name, _, market = args[1].partition("@")
        root = Path(state["marketplaces"][market])
        manifest = json.loads((root / ".agents/plugins/marketplace.json").read_text())
        entry = next(p for p in manifest["plugins"] if p["name"] == name)
        source = root / entry["source"]["path"]
        body = json.loads((source / ".codex-plugin/plugin.json").read_text())
        version = body.get("version") or "local"
        dest = HOME / "plugins" / "cache" / market / name
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(source, dest / version)
        state["plugins"][args[1]] = {"version": version, "enabled": True}
        save(state)
        return 0
    if args[:1] == ["list"]:
        market = args[args.index("--marketplace") + 1]
        installed = [
            {
                "pluginId": pid,
                "name": pid.partition("@")[0],
                "marketplaceName": market,
                "version": info["version"],
                "installed": True,
                "enabled": info["enabled"],
            }
            for pid, info in state["plugins"].items()
            if pid.endswith(f"@{market}")
        ]
        print(json.dumps({"installed": installed, "available": []}))
        return 0
    return 2


def _content_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return "sha256:" + digest.hexdigest()


def hooks() -> list[dict[str, Any]]:
    state = load()
    try:
        config = tomllib.loads((HOME / "config.toml").read_text())
    except FileNotFoundError:
        config = {}
    trusted = config.get("hooks", {}).get("state", {})
    out: list[dict[str, Any]] = []
    for pid, info in state["plugins"].items():
        name, _, market = pid.partition("@")
        root = HOME / "plugins" / "cache" / market / name / info["version"]
        body = json.loads((root / "hooks/hooks.json").read_text())
        content = _content_hash(root)
        for event, groups in body["hooks"].items():
            for g, group in enumerate(groups):
                for h, handler in enumerate(group["hooks"]):
                    key = f"{pid}:hooks/hooks.json:{_SNAKE[event]}:{g}:{h}"
                    declaration = (
                        "sha256:"
                        + hashlib.sha256(
                            json.dumps([event, handler], sort_keys=True).encode()
                        ).hexdigest()
                    )
                    saved = trusted.get(key, {})
                    ok = (saved.get("trusted_hash"), saved.get("trusted_content_hash"))
                    if ok == (declaration, content):
                        status = "trusted"
                    elif saved:
                        status = "modified"
                    else:
                        status = "untrusted"
                    out.append(
                        {
                            "key": key,
                            "eventName": event[0].lower() + event[1:],
                            "command": handler["command"],
                            "source": "plugin",
                            "pluginId": pid,
                            "currentHash": f"{declaration}/{content}",
                            "trustStatus": status,
                        }
                    )
    return out


def app_server() -> int:
    ready = False
    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        method, ident = message.get("method"), message.get("id")
        if ident is None:
            continue
        if method == "initialize":
            ready = True
            result: Any = {"userAgent": "fake", "codexHome": str(HOME)}
        elif not ready:
            reply = {
                "id": ident,
                "error": {"code": -32600, "message": "Not initialized"},
            }
            print(json.dumps(reply), flush=True)
            continue
        elif method == "hooks/list":
            # A notification between the request and its reply.
            print(json.dumps({"method": "skills/changed", "params": {}}), flush=True)
            cwds = message.get("params", {}).get("cwds") or [os.getcwd()]
            result = {
                "data": [
                    {"cwd": c, "hooks": hooks(), "warnings": [], "errors": []}
                    for c in cwds
                ]
            }
        else:
            reply = {"id": ident, "error": {"code": -32601, "message": "no method"}}
            print(json.dumps(reply), flush=True)
            continue
        print(json.dumps({"id": ident, "result": result}), flush=True)
    return 0


def _daemon_pid() -> int | None:
    try:
        pid = json.loads((HOME / "app-server-daemon" / "daemon.pid").read_text())["pid"]
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return None
    return pid


def _wait(check: Any) -> bool:
    deadline = time.monotonic() + 10
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def daemon(args: list[str]) -> int:
    pid = _daemon_pid()
    if args == ["start"]:
        if pid is not None:
            print(json.dumps({"status": "alreadyRunning", "backend": "pid"}))
            return 0
        python = os.environ.get("FAKE_CODEX_PYTHON", sys.executable)
        script = Path(__file__).resolve().parent / "fake_codex_daemon.py"
        with open(HOME / "fake-daemon.log", "ab") as errors:
            subprocess.Popen(
                [python, str(script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                start_new_session=True,
            )
        if not _wait(lambda: _daemon_pid() is not None):
            print("fake daemon did not start", file=sys.stderr)
            return 1
        print(json.dumps({"status": "started", "pid": _daemon_pid()}))
        return 0
    if args == ["stop"]:
        if pid is not None:
            os.kill(pid, signal.SIGTERM)
            _wait(lambda: _daemon_pid() is None)
        print(json.dumps({"status": "stopped"}))
        return 0
    return 2


def main(args: list[str]) -> int:
    log_call(args)
    if args and args[0] == os.environ.get("FAKE_CODEX_FAIL"):
        print("fake failure", file=sys.stderr)
        return 1
    if args[:1] == ["plugin"]:
        return plugin(args[1:])
    if args[:2] == ["app-server", "daemon"]:
        return daemon(args[2:])
    if args[:1] == ["app-server"]:
        return app_server()
    print(f"fake codex: not supported: {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
