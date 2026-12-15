#!/usr/bin/env python3
"""The program of the fake harness (see `harness_fake`).

`program.py ROOT run SID CWD [PROMPT]` runs session SID until SIGTERM. It
writes its pid to `ROOT/live/SID.pid`. A new session gets a start record
with CWD. With PROMPT, the log gets the prompt and a reply. Each run adds a
line to `ROOT/runs.jsonl`.

`program.py ROOT attach SID` does nothing: the tests replace the attach.

`program.py ROOT say SID TEXT` adds a prompt and a reply to the log of SID,
as if the user typed TEXT in the terminal of the session.
"""

import json
import os
import signal
import sys
import time
from pathlib import Path


def say(root: Path, sid: str, text: str) -> None:
    with (root / "sessions" / f"{sid}.jsonl").open("a") as f:
        f.write(json.dumps({"type": "prompt", "text": text}) + "\n")
        f.write(json.dumps({"type": "reply", "text": f"ok: {text}"}) + "\n")


def run(root: Path, sid: str, cwd: str, prompt: str | None) -> None:
    (root / "live").mkdir(parents=True, exist_ok=True)
    (root / "sessions").mkdir(parents=True, exist_ok=True)
    pid_file = root / "live" / f"{sid}.pid"
    log = root / "sessions" / f"{sid}.jsonl"
    with (root / "runs.jsonl").open("a") as f:
        record = {"session": sid, "prompt": prompt, "cwd": os.getcwd()}
        record["launch"] = os.environ.get("HYPERSPACE_LAUNCH")
        f.write(json.dumps(record) + "\n")
    if not log.exists():
        log.write_text(json.dumps({"type": "start", "cwd": cwd}) + "\n")
    if prompt is not None:
        say(root, sid, prompt)

    def stop(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    pid_file.write_text(str(os.getpid()))
    try:
        while True:
            time.sleep(1)
    finally:
        pid_file.unlink(missing_ok=True)


def main() -> None:
    root, command, *args = sys.argv[1:]
    if command == "run":
        run(Path(root), args[0], args[1], args[2] if len(args) > 2 else None)
    elif command == "say":
        say(Path(root), args[0], args[1])
    elif command == "attach":
        pass
    else:
        raise SystemExit(f"unknown command {command}")


if __name__ == "__main__":
    main()
