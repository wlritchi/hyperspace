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

With no `-i` and no `--conversation`, it makes no conversation until it reads
the first message from standard input (H-2 in the attach new harness spec).
Then it reads each further line of standard input as a message. The message
`/clear` releases the presence lock, and takes the lock of a new conversation
with no log (H-4, K-4 in the agy clear spec).
"""

import fcntl
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import IO


def main() -> int:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("1.5.22-fake")
        return 0
    data = Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"])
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
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if sid is None and prompt is None:
        print("fake agy: no conversation", flush=True)
        line = sys.stdin.readline()
        if not line:
            return 0
        prompt = line.strip()
        if prompt == "/clear":
            prompt = None
    if sid is None or mode == "other":
        sid = str(uuid.uuid4())
    lock = hold(data, sid)
    if mode == "trust":
        print("Accessing workspace:\n\n" + os.getcwd() + "\n")
        print("Do you trust the contents of this project?", flush=True)
    else:
        print(f"fake agy {sid}", flush=True)
    if prompt is not None:
        write_turn(data, sid, prompt)
    for line in sys.stdin:
        message = line.strip()
        if message == "/clear":
            lock.close()
            sid = str(uuid.uuid4())
            lock = hold(data, sid)
            print(f"fake agy {sid}", flush=True)
        elif message:
            write_turn(data, sid, message)
    while True:
        time.sleep(60)


def hold(data: Path, sid: str) -> IO[str]:
    """Make the conversation, and hold its presence lock until the file
    closes, as agy does (G-4)."""
    for sub in ("presence", "conversations"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    (data / "conversations" / f"{sid}.db").touch()
    lock = open(data / "presence" / f"{sid}.lock", "a")  # noqa: SIM115
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def write_turn(data: Path, sid: str, prompt: str) -> None:
    """Append the steps of one turn to the log of the conversation."""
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


if __name__ == "__main__":
    raise SystemExit(main())
