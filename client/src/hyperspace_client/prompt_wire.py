"""The first message over the terminal of a remote attach. Keep the
message out of the command line, including the Kubernetes exec URL."""

from __future__ import annotations

import base64
import os
import sys
import termios
import tty
from collections.abc import Callable
from dataclasses import dataclass

from hyperspace_protocol import MAX_LAUNCH_PROMPT

# Private OSC sequences. An old client rejects the option and never sends
# READY. Only send text after the far end has disabled echo and line editing.
READY = b"\x1b]777;hyperspace-ready\x07"
STARTED = b"\x1b]777;hyperspace-started\x07"


@dataclass
class Sender:
    text: str
    started: Callable[[], None]
    sent: bool = False
    accepted: bool = False
    tail: bytes = b""

    def output(self, fd: int, data: bytes) -> None:
        """A marker can straddle two reads."""
        chunk = self.tail + data
        if not self.sent and READY in chunk:
            # No control characters or SSH escapes in the message.
            payload = base64.b64encode(self.text.encode()) + b"\n"
            while payload:
                payload = payload[os.write(fd, payload) :]
            self.sent = True
            self.tail = b""
        elif self.sent and not self.accepted and STARTED in chunk:
            self.accepted = True
            self.started()
        else:
            self.tail = chunk[-max(len(READY), len(STARTED)) :]


def receive() -> str:
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        os.write(sys.stdout.fileno(), READY)
        buf = bytearray()
        while len(buf) <= 2 * MAX_LAUNCH_PROMPT:
            data = os.read(fd, 4096)
            if not data or b"\x03" in data:
                raise EOFError
            buf.extend(data)
            if b"\n" in data:
                return base64.b64decode(buf.partition(b"\n")[0], validate=True).decode()
        raise ValueError("remote prompt too long")
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)


def acknowledge() -> None:
    os.write(sys.stdout.fileno(), STARTED)
