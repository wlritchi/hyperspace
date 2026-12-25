"""A read-only status line for the session on the screen."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hyperspace_protocol import (
    MAX_STATUS_NOTE,
    READY_REASONS,
    STATUSES,
    WAKE_KINDS,
    validate_session_id,
)

BLUE = "#8AADF4"
YELLOW = "#EED49F"
GREEN = "#A6DA95"
GREY = "#939AB7"
RED = "#ED8796"
DEADLINE = 0.8
REFRESH = 1.0


def shorten(value: object, width: int) -> str:
    """One line of terminal text. Drop escape sequences and format controls,
    including overrides of the direction of the text."""
    from wcwidth import clip, wcswidth

    from hyperspace_client.status import printable

    if not isinstance(value, str) or width < 1:
        return ""
    line = " ".join(printable(value[:MAX_STATUS_NOTE]).split())
    text = "".join(c for c in line if c.isprintable())
    if wcswidth(text) <= width:
        return text
    return clip(text, 0, width - 1).rstrip() + "…"


@dataclass(frozen=True)
class Segment:
    label: str
    color: str
    attention: str = ""
    urgent: bool = False
    note: str = ""

    def ansi(self, width: int) -> str:
        def paint(text: str, color: str) -> str:
            if not text or os.getenv("NO_COLOR"):
                return text
            rgb = ";".join(str(int(color[i : i + 2], 16)) for i in (1, 3, 5))
            return f"\033[38;2;{rgb}m{text}\033[0m"

        label = self.label
        if len(label) + len(self.attention) + 1 > width and self.attention:
            label = label.partition(":")[0]
        label = shorten(label, width)
        parts = [paint(label, self.color)]
        left = width - len(label) - 1
        if self.attention:
            parts.append(
                paint(shorten(self.attention, left), RED if self.urgent else YELLOW)
            )
            left -= len(self.attention) + 1
        if self.note and left > 1:
            parts.append(paint(shorten(self.note, left), self.color))
        return " ".join(filter(None, parts))


def _count(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


def segment(state: Mapping[str, Any], note_width: int) -> Segment | None:
    event = state.get("status") or {}
    status = event.get("status")
    # A server without request summaries omits the field.
    summary = state.get("requests") or {}
    count = _count(summary.get("outstanding"))
    if status not in STATUSES and not count:
        return None
    urgent = min(count, _count(summary.get("urgent")))
    blocked = min(count, _count(summary.get("blocked")))
    attention = str(count) if count else ""
    if urgent:
        attention += f" !{urgent}"
    if blocked:
        attention += f" B{blocked}"
    color = BLUE
    label = str(status)
    if status not in STATUSES:
        label, color = "asked", YELLOW
    elif status == "working" and count:
        label = "working:asked"
    elif status == "ready":
        reason = event.get("reason")
        if count and reason in (None, "idle"):
            reason = "asked"
        color = GREEN if reason == "idle" else YELLOW
        if reason in READY_REASONS:
            label += ":" + reason
    elif status == "waiting" and event.get("wake") in WAKE_KINDS:
        label += ":" + event["wake"]
    elif status == "done":
        color = GREY
    return Segment(
        label, color, attention, bool(urgent), shorten(event.get("note"), note_width)
    )


def _read(harness: str, sid: str, note_width: int) -> Segment | None:
    # Local imports: the configuration imports the harness API. Load it
    # inside the deadline, with the same noninteractive policy as a hook.
    from hyperspace_client import config
    from hyperspace_client.api import Api

    cfg = config.load()
    with Api(*cfg.require_server(), timeout=0.5) as api:
        return segment(api.state(harness, sid), note_width)


class StatusLine:
    """One reader per provider. Only a result for the displayed id can
    appear. Keep at most one read in flight, even if DNS stops responding."""

    def __init__(self, harness: str, note_width: int) -> None:
        self.harness = harness
        self.note_width = note_width
        self._worker: threading.Thread | None = None
        self._sid = ""
        self._until = 0.0
        self._last: Segment | None = None

    def read(self, sid: object) -> Segment | None:
        if not isinstance(sid, str):
            return None
        try:
            validate_session_id(sid)
        except ValueError:
            return None
        if self._sid == sid and time.monotonic() < self._until:
            return self._last
        if self._worker and self._worker.is_alive():
            return None
        result = None

        def fetch() -> None:
            nonlocal result
            try:
                result = _read(self.harness, sid, self.note_width)
            except Exception:  # noqa: BLE001
                # An offline server or a malformed reply must not stop the UI.
                result = None

        self._worker = threading.Thread(target=fetch, daemon=True)
        try:
            self._worker.start()
        except RuntimeError:
            return None
        self._worker.join(DEADLINE)
        self._last = None if self._worker.is_alive() else result
        self._sid = sid
        self._until = time.monotonic() + REFRESH
        return self._last

    def command(self, id_key: str, width_key: str | None = None) -> None:
        """One JSON object on stdin, one optional ANSI segment on stdout."""
        try:
            data: dict[str, Any] = json.load(sys.stdin)
            columns = data.get(width_key) if width_key else None
            width = int(columns or os.environ.get("COLUMNS", "80"))
            item = self.read(data.get(id_key))
            if item and (line := item.ansi(width - 4)):
                print(line)
        except (ValueError, TypeError, AttributeError, OSError, OverflowError):
            return
