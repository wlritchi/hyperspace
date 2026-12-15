# vim: filetype=python
"""A fake Codex daemon for the tests of the Codex driver. `fake_codex.py app-server
daemon start` runs it in the background with the Python of the tests (it
needs `websockets`). It never runs a model. It follows what Codex 0.177.4
does (see "Facts about Codex" in the harness plugins spec):

- It writes its pid to `$CODEX_HOME/app-server-daemon/daemon.pid`, and
  serves JSON-RPC over a WebSocket on a socket in a short temporary
  directory. `$CODEX_HOME/app-server-control/app-server-control.sock` is a
  symlink to it (X-7).
- `thread/start` makes a thread with a UUID of version 7 and loads it: the
  daemon holds the `flock` of `thread-writer-locks/<id>.lock` (X-11). The
  thread has no rollout before its first turn (X-23).
- `turn/start` writes the rollout: `session_meta` at the first turn, then a
  turn whose reply is `ok: <prompt>`.
- `turn/start` and `thread/resume` find the rollout of a thread as Codex:
  by its index row, else by the newest rollout name. They add the row
  (X-30, X-33).
- `thread/resume` loads a thread with a rollout, else fails (X-23).
- `thread/name/set` and `thread/read` as Codex. `fake/unload` unloads a
  thread at once, in place of the delay of X-12.

Each request goes to `$CODEX_HOME/fake-daemon-calls.jsonl`, with the
client name of its connection.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from websockets.sync.server import ServerConnection, unix_serve

from codex_rollouts import index, index_rows, line, meta, turn

HOME = Path(os.environ["CODEX_HOME"])
PID = HOME / "app-server-daemon" / "daemon.pid"
LINK = HOME / "app-server-control" / "app-server-control.sock"
LOCKS = HOME / "thread-writer-locks"
CALLS = HOME / "fake-daemon-calls.jsonl"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_NAME = re.compile(
    rf"rollout-(?P<time>[0-9T-]+)-(?P<thread>{_UUID})(?:_(?P<rollout>{_UUID}))?\.jsonl"
)

_lock = threading.Lock()
# Thread id to its open lock file, for each loaded thread.
_loaded: dict[str, int] = {}
# Thread id to (cwd, name), for each thread that this daemon knows.
_threads: dict[str, dict[str, Any]] = {}


def _uuid7() -> str:
    ms = int(time.time() * 1000)
    rand = uuid.uuid4().int & ((1 << 74) - 1)
    value = (ms << 80) | (0x7 << 76) | ((rand >> 62) << 64) | (0b10 << 62)
    value |= rand & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


def _rollout(tid: str) -> Path | None:
    """The rollout of the thread, as Codex finds it: the rollout of its
    index row, else the newest rollout name, and then a new row for it
    (X-30, X-33)."""
    row = index_rows(HOME).get(tid)
    if row is not None:
        path = Path(row[0])
        return path if path.exists() else None
    found = [
        p
        for p in (HOME / "sessions").rglob(f"rollout-*-{tid}*.jsonl")
        if (m := _NAME.fullmatch(p.name)) is not None and m["thread"] == tid
    ]
    if not found:
        return None
    path = max(found, key=_order)
    index(HOME, [(tid, str(path), None, None)])
    return path


def _order(path: Path) -> tuple[str, str]:
    m = _NAME.fullmatch(path.name)
    assert m is not None
    return (m["time"], m["rollout"] or m["thread"])


def _load(tid: str) -> None:
    if tid in _loaded:
        return
    LOCKS.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCKS / f"{tid}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    _loaded[tid] = fd


def _unload(tid: str) -> None:
    fd = _loaded.pop(tid, None)
    if fd is not None:
        os.close(fd)


class Failure(Exception):
    pass


def _text(params: dict[str, Any]) -> str:
    return "".join(i.get("text", "") for i in params.get("input", []))


def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "thread/start":
        tid = _uuid7()
        _threads[tid] = {"cwd": params["cwd"], "params": params}
        _load(tid)
        return {"thread": {"id": tid, "cwd": params["cwd"], "turns": []}}
    tid = params.get("threadId", "")
    if method == "turn/start":
        if tid not in _loaded:
            raise Failure(f"thread not loaded: {tid}")
        path = _rollout(tid)
        if path is None:
            now = datetime.now(UTC)
            day = HOME / "sessions" / now.strftime("%Y/%m/%d")
            day.mkdir(parents=True, exist_ok=True)
            path = day / f"rollout-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{tid}.jsonl"
            path.write_bytes(meta(tid, cwd=_threads[tid]["cwd"]))
            index(HOME, [(tid, str(path), None, None)])
        prompt = _text(params)
        with open(path, "ab") as f:
            f.write(turn(prompt, f"ok: {prompt}"))
        return {"turn": {"id": "t", "status": "inProgress"}}
    if method == "thread/resume":
        path = _rollout(tid)
        if path is None:
            raise Failure(f"no rollout found for thread id {tid}")
        cwd = params.get("cwd")
        info = _threads.setdefault(tid, {"cwd": cwd})
        if cwd:
            info["cwd"] = cwd
            with open(path, "ab") as f:
                f.write(line("turn_context", {"turn_id": "r", "cwd": cwd}))
        _load(tid)
        return {"thread": {"id": tid, "cwd": info["cwd"]}}
    if method == "thread/name/set":
        _threads.setdefault(tid, {})["name"] = params["name"]
        return {}
    if method == "thread/read":
        status = "idle" if tid in _loaded else "notLoaded"
        return {"thread": {"id": tid, "status": {"type": status}}}
    if method == "fake/unload":
        _unload(tid)
        return {}
    raise Failure(f"no method {method}")


def handler(ws: ServerConnection) -> None:
    client = None
    for raw in ws:
        message = json.loads(raw)
        method, ident = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            client = params.get("clientInfo", {}).get("name")
        with _lock:
            with open(CALLS, "a") as f:
                f.write(json.dumps({"client": client, **message}) + "\n")
            if ident is None:
                continue
            try:
                result = {} if method == "initialize" else call(method, params)
            except Failure as exc:
                reply: dict[str, Any] = {
                    "id": ident,
                    "error": {"code": -32600, "message": str(exc)},
                }
            else:
                reply = {"id": ident, "result": result}
        ws.send(json.dumps(reply))


def main() -> int:
    run = Path(tempfile.mkdtemp(prefix="hs-fcd-", dir="/tmp"))
    sock = run / "s"
    LINK.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    LINK.unlink(missing_ok=True)
    LINK.symlink_to(sock)
    PID.parent.mkdir(parents=True, exist_ok=True)
    with unix_serve(handler, str(sock)) as server:
        os.chmod(sock, 0o600)
        PID.write_text(json.dumps({"pid": os.getpid()}))

        def stop(_signum: int, _frame: object) -> None:
            threading.Thread(target=server.shutdown).start()

        signal.signal(signal.SIGTERM, stop)
        server.serve_forever()
    PID.unlink(missing_ok=True)
    sock.unlink(missing_ok=True)
    run.rmdir()
    return 0


if __name__ == "__main__":
    sys.exit(main())
