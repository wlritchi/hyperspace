#!/usr/bin/env python3
# vim: filetype=python
"""A fake `agy` for the tests of the agy driver. It uses the data directory
in `ANTIGRAVITY_APP_DATA_DIR` as agy 1.5.22 does: it holds the `flock` of
the conversation's presence file while it runs (G-4), and writes the steps of
its first prompt to the log (G-1). It records each start in `runs.jsonl` of
the data directory. `fake-agy.json` there sets a mode:

- `normal`: as above, until a signal ends it.
- `trust`: also show agy's trust prompt (G-7).
- `exit`: print an error and exit at once.
- `other`: open a new conversation, also for `--conversation`.

`agy plugin list --json` and `agy plugin install <dir>` use `plugins.json`
there. With `FAKE_AGY_PLUGIN` (a plugin directory), the fake also runs the
plugin's hook script for the first turn.
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path


def plugin(data: Path, args: list[str]) -> int:
    """`agy plugin list --json` and `agy plugin install <dir>`, with the
    list in `plugins.json` of the data directory."""
    path = data / "plugins.json"
    try:
        plugins = json.loads(path.read_text())
    except (OSError, ValueError):
        plugins = []
    if args == ["list", "--json"]:
        print(json.dumps(plugins))
        return 0
    if len(args) == 2 and args[0] == "install":
        source = Path(args[1])
        manifest = json.loads(
            (source / ".antigravity-plugin" / "plugin.json").read_text()
        )
        name = manifest["name"]
        plugins = [p for p in plugins if p.get("name") != name]
        plugins.append(
            {"name": name, "enabled": True, "version": manifest.get("version")}
        )
        data.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(plugins))
        return 0
    print(f"fake agy: plugin {args}: not known", file=sys.stderr)
    return 2


def run_hooks(data: Path, plugin: Path, sid: str, prompt: str, new: bool) -> None:
    """Run the plugin's hook script for the first turn, as agy does: with
    this process as the parent, in the plugin root (P-1 to P-5 in the agy
    plugin spec). Record each output in `hooks.jsonl`."""
    transcript = (
        data / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    base = {
        "conversationId": sid,
        "rootConversationId": sid,
        "transcriptPath": str(transcript),
        "workspacePaths": [os.getcwd()],
        "cwd": os.getcwd(),
        "modelName": "fake",
        "lastUserInput": prompt,
    }
    events: list[tuple[str, dict[str, object]]] = [("SessionStart", {})] if new else []
    events += [
        ("PreInvocation", {"invocationNum": 0, "initialNumSteps": 1}),
        ("Stop", {"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}),
    ]
    env = {**os.environ, "PLUGIN_ROOT": str(plugin), "ANTIGRAVITY_CONVERSATION_ID": sid}
    for event, extra in events:
        done = subprocess.run(
            ["sh", str(plugin / "hooks" / "agy-hook.sh"), event],
            input=json.dumps({**base, **extra, "hookEventName": event}),
            cwd=plugin,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        with open(data / "hooks.jsonl", "a") as f:
            f.write(json.dumps({"event": event, "stdout": done.stdout}) + "\n")


def main() -> int:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("1.5.22-fake")
        return 0
    data = Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"])
    if args[:1] == ["plugin"]:
        return plugin(data, args[1:])
    try:
        mode = json.loads((data / "fake-agy.json").read_text()).get("mode", "normal")
    except (OSError, ValueError):
        mode = "normal"
    env = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(("HYPERSPACE_LAUNCH", "SUBSPACE_", "CLAUDE_", "ANTIGRAVITY_"))
    }
    with open(data / "runs.jsonl", "a") as f:
        f.write(json.dumps({"argv": args, "cwd": os.getcwd(), "env": env}) + "\n")
    if mode == "exit":
        print("error: the fake agy failed", flush=True)
        return 1
    sid = None
    prompt = None
    i = 0
    while i < len(args):
        if args[i] == "--conversation":
            sid, i = args[i + 1], i + 2
        elif args[i] == "-i":
            prompt, i = args[i + 1], i + 2
        else:
            i += 1
    if sid is None or mode == "other":
        sid = str(uuid.uuid4())
    for sub in ("presence", "conversations"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    (data / "conversations" / f"{sid}.db").touch()
    # Open until the process ends, as the lock of agy.
    lock = open(data / "presence" / f"{sid}.lock", "a")  # noqa: SIM115
    fcntl.flock(lock, fcntl.LOCK_EX)
    if mode == "trust":
        print("Accessing workspace:\n\n" + os.getcwd() + "\n")
        print("Do you trust the contents of this project?", flush=True)
    else:
        print(f"fake agy {sid}", flush=True)
    if prompt is not None:
        log = data / "brain" / sid / ".system_generated" / "logs"
        log.mkdir(parents=True, exist_ok=True)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        steps = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": now,
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": now,
                "content": "ok",
            },
        ]
        with open(log / "transcript_full.jsonl", "a") as f:
            f.writelines(json.dumps(s) + "\n" for s in steps)
        hooks = os.environ.get("FAKE_AGY_PLUGIN")
        if hooks:
            run_hooks(data, Path(hooks), sid, prompt, new="--conversation" not in args)
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())
