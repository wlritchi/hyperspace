# vim: filetype=python
"""The rules of projects (see the projects spec): the stored project of a
session, the root session, the shown project, and the cycle check.

The rules work on one snapshot of the sessions of an account. They do not
read the index, so that the store reads the rows once for a list, and the
tests can give rows directly.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from hyperspace_protocol import MAX_PROJECT_STEPS, ROOT, ProjectRule


@dataclass(frozen=True)
class Node:
    """The columns of a session row that the rules use."""

    harness: str
    session_id: str
    status: str | None = None
    top_level: bool = True
    # The project of the latest project event, if the session has one.
    project: str | None = None
    origin: str | None = None
    continued_in: str | None = None

    @property
    def open(self) -> bool:
        return self.status != "done"


class Graph:
    """The projects of the sessions of one account.

    Session ids are unique in an account in practice. If two harnesses have
    the same id, the rules use the first row.
    """

    def __init__(self, nodes: Iterable[Node], pointer: str | None) -> None:
        self.nodes: dict[str, Node] = {}
        for n in nodes:
            self.nodes.setdefault(n.session_id, n)
        # The session that continued in each session (its last
        # `continued-in` link).
        self._continued_from: dict[str, str] = {}
        for n in self.nodes.values():
            if n.continued_in is not None and n.continued_in != n.session_id:
                self._continued_from[n.continued_in] = n.session_id
        self.pointer = pointer
        self.root = self._follow(pointer, set()) if pointer in self.nodes else None
        self._stored: dict[str, tuple[str, ProjectRule]] = {}
        self._shown: dict[str, tuple[str | None, str | None]] = {}
        self._under: dict[str, int] | None = None

    def stored(self, sid: str) -> tuple[str, ProjectRule]:
        """The stored project of `sid`, and the rule that gave it."""
        found = self._stored.get(sid)
        if found is not None:
            return found
        x = sid
        seen = {sid}
        while True:
            n = self.nodes.get(x)
            own = x == sid
            if n is not None and n.project is not None:
                found = (n.project, "event" if own else "continued")
                break
            before = self._continued_from.get(x)
            if before is not None and before not in seen:
                seen.add(before)
                x = before
                continue
            if n is not None and n.origin is not None and n.origin in self.nodes:
                found = (n.origin, "origin" if own else "continued")
                break
            found = (ROOT, "default" if own else "continued")
            break
        self._stored[sid] = found
        return found

    def _follow(self, x: str, seen: set[str]) -> str:
        """Step 3: from a `done` session, go to the session that it
        continued in, while that is a session of the account."""
        while True:
            n = self.nodes.get(x)
            if n is None or n.open or n.continued_in is None:
                return x
            if n.continued_in not in self.nodes or n.continued_in in seen:
                return x
            seen.add(x)
            x = n.continued_in

    def _place(self, x: str, seen: set[str]) -> tuple[str | None, bool]:
        """Steps 2 to 5 from `x`: the session under which a session whose
        path reaches `x` shows (None: the top level), and True if the path
        went past a session that is not the root session in step 5."""
        passed = False
        for _ in range(MAX_PROJECT_STEPS):
            if x == ROOT:
                if self.root is None:
                    return None, passed
                x = self.root
            x = self._follow(x, seen)
            if x in seen:
                return None, passed
            seen.add(x)
            n = self.nodes.get(x)
            if n is not None and n.open and n.top_level:
                return x, passed
            if x == self.root:
                return None, passed
            x = self.stored(x)[0]
            passed = True
        return None, passed

    def shown(self, sid: str) -> tuple[str | None, str | None]:
        """The shown project of `sid` (None: the top level), and the `via`
        session: the stored project, if the path went past a session in
        step 5."""
        found = self._shown.get(sid)
        if found is not None:
            return found
        if sid == self.root:
            found = (None, None)
        else:
            project = self.stored(sid)[0]
            shown, passed = self._place(project, {sid})
            found = (shown, project if passed and project != ROOT else None)
        self._shown[sid] = found
        return found

    def heir(self, sid: str) -> str | None:
        """Where the sessions whose path reaches `sid` show. For a `done`
        session, where the sessions that showed under it show now."""
        return self._place(sid, set())[0]

    def under(self, sid: str) -> int:
        """The number of open top-level sessions that show directly under
        `sid`."""
        if self._under is None:
            counts: dict[str, int] = {}
            for n in self.nodes.values():
                if not n.open or not n.top_level or n.session_id == self.root:
                    continue
                shown = self.shown(n.session_id)[0]
                if shown is not None:
                    counts[shown] = counts.get(shown, 0) + 1
            self._under = counts
        return self._under.get(sid, 0)

    def is_root(self, sid: str) -> bool:
        """True for the root session and for the session of the root
        pointer."""
        return sid in (self.root, self.pointer)

    def makes_cycle(self, sid: str, project: str) -> bool:
        """True if `sid` is `project`, or is on the path of stored projects
        up from `project`. The path stops at the root session, whose stored
        project the server ignores."""
        x: str | None = project
        seen: set[str] = set()
        for _ in range(MAX_PROJECT_STEPS * 4):
            if x == ROOT:
                x = self.root
            if x is None:
                return False
            if x == sid:
                return True
            if x in seen or x == self.root:
                return False
            seen.add(x)
            x = self.stored(x)[0]
        return False
