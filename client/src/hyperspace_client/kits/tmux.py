"""The tmux server of Hyperspace, for a driver whose harness has no
background mode: the driver runs each harness process in a tmux session of
its own tmux server (`tmux -L hyperspace`), and attach connects the terminal
to that session. See "The agy driver" in the agy sessions spec."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hyperspace_client.kits.process import child_env

SOCKET = "hyperspace"
# Another socket name, for tests.
SOCKET_ENV = "HYPERSPACE_TMUX_SOCKET"
# The settings of the tmux server when the user has no
# `$XDG_CONFIG_HOME/hyperspace/tmux.conf`. Ctrl+Z goes back to the attach
# list, as from a harness's own attach command (A-2 in the attach spec).
TMUX_CONF = "bind -n C-z detach-client\nset -g status off\n"
# Variables of the client's terminal that the tmux server and its panes must
# not get, in addition to the session variables of the harnesses.
NOT_INHERITED = ("TMUX", "TMUX_PANE")
_TIMEOUT = 10.0


def tmux_config(config_home: Path, state_dir: Path) -> Path:
    """The configuration of the tmux server: the user's file, else a file
    with the settings of `TMUX_CONF`. Never `~/.tmux.conf`, whose plugins can
    restore or save sessions (G-10 in the agy sessions spec)."""
    own = config_home / "tmux.conf"
    if own.is_file():
        return own
    path = state_dir / "tmux.conf"
    try:
        if path.read_text() == TMUX_CONF:
            return path
    except OSError:
        pass
    state_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(TMUX_CONF)
    return path


class TmuxError(Exception):
    pass


@dataclass(frozen=True)
class Pane:
    """The first pane of a tmux session: its pid, the creation time of the
    session (epoch seconds), whether a client is attached to the session, and
    the start directory of the session."""

    pid: int
    created: float
    attached: bool
    path: str


@dataclass
class Tmux:
    """The tmux server. Each command runs with the launcher's child
    environment, so that a server that the command starts keeps no variable
    of a session, and with no `TMUX`, so that it works in the user's tmux."""

    config: Path
    socket: str = SOCKET
    binary: str = "tmux"
    # More variables that the server must not get, from the driver.
    drop: tuple[str, ...] = ()

    def _base(self) -> list[str]:
        return [self.binary, "-L", self.socket, "-f", str(self.config)]

    def _env(self) -> dict[str, str]:
        env = child_env()
        for name in (*NOT_INHERITED, *self.drop):
            env.pop(name, None)
        return env

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [*self._base(), *args],
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT,
                env=self._env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TmuxError(f"tmux {args[0]}: {exc}") from None

    def sessions(self) -> dict[str, int]:
        """The pane pid of each session. A server that does not run has no
        sessions."""
        return {name: pane.pid for name, pane in self.panes().items()}

    def panes(self) -> dict[str, Pane]:
        """The pane of each session."""
        fields = ("session_name", "pane_pid", "session_created", "session_attached")
        form = "\t".join(f"#{{{f}}}" for f in (*fields, "session_path"))
        done = self._run(["list-panes", "-a", "-F", form])
        out: dict[str, Pane] = {}
        if done.returncode != 0:
            return out
        for line in done.stdout.splitlines():
            name, pid, created, attached, path = (line.split("\t", 4) + [""] * 5)[:5]
            if name and pid.isdigit() and created.isdigit():
                pane = Pane(int(pid), float(created), attached not in ("", "0"), path)
                out.setdefault(name, pane)
        return out

    def new(self, name: str, cwd: str, env: Mapping[str, str], argv: list[str]) -> None:
        """Start a session whose pane runs `argv` with no shell, so that the
        pane pid is the pid of the command (G-5 in the agy sessions spec).
        The server keeps the environment of the client that started it, so
        the variables of this command go with `-e`."""
        args = ["new-session", "-d", "-s", name, "-c", cwd]
        for key, value in env.items():
            args += ["-e", f"{key}={value}"]
        done = self._run([*args, "--", *argv])
        if done.returncode != 0:
            raise TmuxError(
                f"tmux new-session: {done.stderr.strip() or done.returncode}"
            )

    def rename(self, old: str, new: str) -> bool:
        return self._run(["rename-session", "-t", f"={old}", new]).returncode == 0

    def kill(self, name: str) -> None:
        self._run(["kill-session", "-t", f"={name}"])

    def clients(self) -> set[str]:
        """The sessions that a tmux client is attached to."""
        done = self._run(["list-clients", "-F", "#{session_name}"])
        if done.returncode != 0:
            # A server that does not run has no clients.
            return set()
        return {line for line in done.stdout.splitlines() if line}

    def capture(self, name: str) -> str:
        done = self._run(["capture-pane", "-p", "-t", f"={name}:"])
        return done.stdout if done.returncode == 0 else ""

    def attach_argv(self, name: str) -> list[str]:
        """The command that attaches this terminal to a session. `env -u`
        removes `TMUX`, so that tmux attaches also inside the user's tmux."""
        return ["env", "-u", "TMUX", *self._base(), "attach-session", "-t", f"={name}"]
