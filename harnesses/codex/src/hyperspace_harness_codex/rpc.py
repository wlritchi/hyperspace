"""A small JSON-RPC client for the app server of Codex (X-7, X-9, X-11,
X-13, X-17 in the harness plugins spec).

Two transports carry the same messages:

- `Stdio`: a `codex app-server` process of this client, one JSON message
  a line. The install uses it, so that it needs no daemon and sees the
  plugins that are installed now.
- `Socket`: the control socket of the daemon,
  `$CODEX_HOME/app-server-control/app-server-control.sock`, with one JSON
  message in each frame of a WebSocket. That path is a symlink to a socket
  in `/tmp/codex-daemon-<uid>/`. Before it connects, the client checks that
  the user owns the socket, the symlink's directory and the socket's
  directory, and that other users cannot write to them.

Each connection starts with `initialize`. The server sends notifications
between the replies; the client skips them.
"""

from __future__ import annotations

import json
import os
import selectors
import stat
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, Self, cast

from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, unix_connect

CLIENT_NAME = "hyperspace"
# The client name on the daemon socket. The daemon takes the originator of
# all its threads (a header to the model provider, and a field of each
# rollout) from the first client that is not in its list of non-originating
# names. With this name from that list, Hyperspace does not change the
# originator of the user's threads.
DAEMON_CLIENT_NAME = "codex_app_server_daemon"
SOCKET = Path("app-server-control") / "app-server-control.sock"
# The longest wait for one reply.
TIMEOUT = 30.0


class RpcError(OSError):
    """The app server failed, or replied with an error."""


class _Transport(Protocol):
    def send(self, message: dict[str, Any]) -> None: ...

    def receive(self, deadline: float) -> dict[str, Any]: ...

    def close(self) -> None: ...


class Client:
    """The requests of the plugin, over a transport."""

    def __init__(
        self,
        transport: _Transport,
        version: str = "0",
        timeout: float = TIMEOUT,
        name: str = CLIENT_NAME,
    ) -> None:
        self._transport = transport
        self.timeout = timeout
        self._next = 0
        try:
            self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": name,
                        "title": "Hyperspace",
                        "version": version,
                    }
                },
            )
            self._transport.send({"method": "initialized"})
        except BaseException:
            transport.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._transport.close()

    def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._next += 1
        ident = self._next
        self._transport.send({"id": ident, "method": method, "params": dict(params)})
        deadline = time.monotonic() + self.timeout
        while True:
            message = self._transport.receive(deadline)
            if message.get("id") != ident or "method" in message:
                continue
            error = message.get("error")
            if error is not None:
                detail = error.get("message") if isinstance(error, dict) else error  # pyright: ignore[reportUnknownMemberType]
                raise RpcError(f"{method}: {detail}")
            result = message.get("result")
            return cast(dict[str, Any], result) if isinstance(result, dict) else {}

    # --- Methods ---------------------------------------------------------------

    def hooks_list(self, cwds: list[str]) -> list[dict[str, Any]]:
        """The hooks that Codex finds for each of `cwds`, with their trust
        key and hash (X-17)."""
        result = self.request("hooks/list", {"cwds": cwds})
        out: list[dict[str, Any]] = []
        for entry in _dicts(result.get("data")):
            out += _dicts(entry.get("hooks"))
        return out

    def reload_user_config(self) -> None:
        """Ask the daemon to reload the user config for all loaded threads.
        The Codex TUI sends this empty batch to reload without an edit."""
        self.request("config/batchWrite", {"edits": [], "reloadUserConfig": True})

    def thread_read(self, thread_id: str) -> dict[str, Any]:
        """The thread, with its status: `notLoaded`, `idle`, `active` or
        `systemError` (X-11)."""
        return self.request("thread/read", {"threadId": thread_id})

    def thread_start(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return self.request("thread/start", params)

    def turn_start(self, thread_id: str, text: str) -> dict[str, Any]:
        return self.request(
            "turn/start",
            {"threadId": thread_id, "input": [{"type": "text", "text": text}]},
        )

    def thread_resume(self, thread_id: str, cwd: str) -> dict[str, Any]:
        """Load the thread, in the working directory `cwd` (X-13). The reply
        has no turns, which can be large."""
        return self.request(
            "thread/resume", {"threadId": thread_id, "cwd": cwd, "excludeTurns": True}
        )

    def thread_name_set(self, thread_id: str, name: str) -> dict[str, Any]:
        return self.request("thread/name/set", {"threadId": thread_id, "name": name})


def _dicts(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast(dict[str, Any], v) for v in cast(list[Any], value) if isinstance(v, dict)
    ]


def _decode(raw: str | bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise RpcError(f"app server: not JSON: {exc}") from None
    if not isinstance(value, dict):
        raise RpcError("app server: a message that is not an object")
    return cast(dict[str, Any], value)


# --- Stdio -------------------------------------------------------------------------


class _Stdio:
    def __init__(self, argv: list[str], env: Mapping[str, str]) -> None:
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=dict(env),
                start_new_session=True,
            )
        except OSError as exc:
            raise RpcError(f"{argv[0]} app-server: {exc}") from None
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._in = self.proc.stdin
        self._out = self.proc.stdout
        self._buffer = b""
        self._selector = selectors.DefaultSelector()
        self._selector.register(self._out, selectors.EVENT_READ)

    def send(self, message: dict[str, Any]) -> None:
        try:
            self._in.write(json.dumps(message).encode() + b"\n")
            self._in.flush()
        except OSError as exc:
            raise RpcError(f"app server: {exc}") from None

    def receive(self, deadline: float) -> dict[str, Any]:
        while b"\n" not in self._buffer:
            left = deadline - time.monotonic()
            if left <= 0 or not self._selector.select(left):
                raise RpcError("app server: no reply")
            chunk = os.read(self._out.fileno(), 65536)
            if not chunk:
                raise RpcError("app server: exited")
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        return _decode(line) if line.strip() else self.receive(deadline)

    def close(self) -> None:
        self._selector.close()
        for stream in (self._in, self._out):
            try:
                stream.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def stdio(codex: str, env: Mapping[str, str], version: str = "0") -> Client:
    """A client of a new `codex app-server` process with the environment
    `env`. Closing the client ends the process."""
    return Client(_Stdio([codex, "app-server"], env), version)


# --- Socket ------------------------------------------------------------------------


def _check_item(item: Path) -> os.stat_result:
    try:
        st = os.lstat(item)
    except OSError as exc:
        raise RpcError(f"{item}: {exc}") from None
    if st.st_uid != os.getuid():
        raise RpcError(f"{item}: another user owns it")
    # The mode of a symlink has no use.
    if not stat.S_ISLNK(st.st_mode) and st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RpcError(f"{item}: other users can write to it")
    return st


def check_owner(path: Path) -> Path:
    """Return the socket of `path`: `path`, or the target of the symlink
    `path`. Raise RpcError unless this user owns the socket, `path` and
    their directories, and other users cannot write to them."""
    _check_item(path.parent)
    if stat.S_ISLNK(_check_item(path).st_mode):
        target = Path(os.path.realpath(path))
        _check_item(target.parent)
    else:
        target = path
    if not stat.S_ISSOCK(_check_item(target).st_mode):
        raise RpcError(f"{path}: not a socket")
    return target


class _Socket:
    def __init__(self, path: Path) -> None:
        # Connect to the checked socket, not through the symlink again.
        target = check_owner(path)
        try:
            self.ws: ClientConnection = unix_connect(
                str(target), "ws://localhost/rpc", open_timeout=TIMEOUT, legacy=True
            )
        except (OSError, WebSocketException) as exc:
            raise RpcError(f"{path}: {exc}") from None

    def send(self, message: dict[str, Any]) -> None:
        try:
            self.ws.send(json.dumps(message))
        except (OSError, WebSocketException) as exc:
            raise RpcError(f"app server: {exc}") from None

    def receive(self, deadline: float) -> dict[str, Any]:
        try:
            raw = self.ws.recv(timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            raise RpcError("app server: no reply") from None
        except (OSError, WebSocketException) as exc:
            raise RpcError(f"app server: {exc}") from None
        return _decode(raw)

    def close(self) -> None:
        self.ws.close()


def socket_path(home: Path) -> Path:
    return home / SOCKET


def connect(home: Path, version: str = "0") -> Client:
    """A client of the daemon of the Codex home `home`."""
    return Client(_Socket(socket_path(home)), version, name=DAEMON_CLIENT_NAME)
