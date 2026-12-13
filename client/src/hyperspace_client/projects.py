"""Projects on the client: the tree of open sessions under their shown
projects (see the projects spec), for `ls --open --tree` and `attach`."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from hyperspace_client.api import Api, ApiError, NotFound, ProjectConflict
from hyperspace_client.state import State
from hyperspace_protocol import (
    ProjectRef,
    ProjectRequest,
    SessionStateBody,
    SessionSummary,
)

log = logging.getLogger("hyperspace")

# The state key of the project that the sync of a new session writes after
# the first upload: a direct launch and `attach --new` have no launch record
# on the server.
_PENDING = "launch_project:{}:{}"


def save_project(
    state: State,
    harness: str,
    sid: str,
    project: str,
    source_kind: str,
    source_session: str | None,
) -> None:
    """Save the project of a new session for its sync (`send_project`)."""
    body: dict[str, Any] = {"project": project, "source_kind": source_kind}
    if source_session and source_session != sid:
        body["source_session"] = source_session
    state.put(_PENDING.format(harness, sid), json.dumps(body))


def send_project(api: Api, state: State, harness: str, sid: str) -> None:
    """Write the saved project of a session as its first project event.
    Keep it while the server does not have the session."""
    key = _PENDING.format(harness, sid)
    saved = state.get(key)
    if not saved:
        return
    request = ProjectRequest(**json.loads(saved), base_seq=0)
    try:
        api.add_project(harness, sid, request)
    except ProjectConflict:
        log.info("%s: the session has a project already", sid)
    except NotFound as exc:
        if exc.detail != "project":
            return
        log.error("%s: project %s: not a session of this host", sid, request["project"])
    except ApiError as exc:
        if not 400 <= exc.status < 500:
            raise
        log.error("%s: project %s: %s", sid, request["project"], exc)
    state.delete(key)


def shown_under(summary: SessionSummary) -> str | None:
    """The id of the shown project of a session, or None for the top
    level."""
    ref = summary["state"].get("shown_under")
    return ref["session_id"] if ref else None


def ref_label(ref: ProjectRef | None, empty: str = "the top level") -> str:
    """A session on the path of projects, for the user: its title, else its
    id."""
    if ref is None:
        return empty
    return ref.get("title") or ref["session_id"]


def is_root(state: SessionStateBody) -> bool:
    return bool(state.get("project", {}).get("root"))


@dataclass
class Tree:
    """The open sessions under their shown projects. The root session and
    the sessions under it are at the top level with the sessions that show
    at the top level, so that the root row does not move each row to the
    right."""

    # The root session, first, if the server gave it.
    root: SessionSummary | None
    top: list[SessionSummary] = field(default_factory=list[SessionSummary])
    under: dict[str, list[SessionSummary]] = field(
        default_factory=dict[str, list[SessionSummary]]
    )

    def children(self, sid: str) -> list[SessionSummary]:
        return self.under.get(sid, [])

    def descendants(self, sid: str) -> list[SessionSummary]:
        """The sessions under `sid`, at each depth."""
        out: list[SessionSummary] = []
        seen = {sid}
        stack = list(reversed(self.children(sid)))
        while stack:
            s = stack.pop()
            if s["session_id"] in seen:
                continue
            seen.add(s["session_id"])
            out.append(s)
            stack.extend(reversed(self.children(s["session_id"])))
        return out

    def parent(self, sid: str) -> str | None:
        """The session under which `sid` shows in the tree, or None at the
        top level."""
        for project, rows in self.under.items():
            if any(s["session_id"] == sid for s in rows):
                return project
        return None

    def rows(
        self, expanded: Callable[[str], bool] | None = None
    ) -> list[tuple[int, SessionSummary]]:
        """The rows in the sequence of the list, with their depths: the root
        row, the sessions at the top level, and under each row whose
        `expanded` is true (all rows if it is None), its sessions."""
        out: list[tuple[int, SessionSummary]] = []
        seen: set[str] = set()

        def add(s: SessionSummary, depth: int) -> None:
            sid = s["session_id"]
            if sid in seen:
                return
            seen.add(sid)
            out.append((depth, s))
            if expanded is None or expanded(sid):
                for c in self.children(sid):
                    add(c, depth + 1)

        if self.root is not None:
            add(self.root, 0)
        for s in self.top:
            add(s, 0)
        return out


def build(
    sessions: Sequence[SessionSummary],
    root: SessionSummary | None,
    key: Callable[[SessionSummary], Any],
) -> Tree:
    """The tree of `sessions`, each level in the sequence of `key`. A
    session whose shown project is not in the list shows at the top
    level."""
    if root is not None:
        sessions = [s for s in sessions if s["session_id"] != root["session_id"]]
        # The root row from the list has the same fields as the root entry,
        # and the root entry also comes for a root that is `done`.
    ids: Collection[str] = {s["session_id"] for s in sessions}
    root_id = root["session_id"] if root is not None else None
    tree = Tree(root)
    for s in sorted(sessions, key=key):
        project = shown_under(s)
        if project is None or project == root_id or project not in ids:
            tree.top.append(s)
        else:
            tree.under.setdefault(project, []).append(s)
    # A cycle of shown projects cannot come from the server, but a list
    # that two pages read at different times can have one. Its sessions go
    # to the top level.
    reachable = {sid for _, s in tree.rows() for sid in [s["session_id"]]}
    for project in list(tree.under):
        for s in tree.under[project]:
            if s["session_id"] not in reachable:
                tree.top.append(s)
                reachable.add(s["session_id"])
        tree.under[project] = [s for s in tree.under[project] if s not in tree.top]
    return tree
