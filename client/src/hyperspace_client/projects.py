"""Projects on the client: the tree of open sessions under their shown
projects (see the projects spec), for `ls --open --tree` and `attach`."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from hyperspace_client.api import Api, ApiError, NotFound, ProjectConflict
from hyperspace_client.config import Config, ConfigError
from hyperspace_client.state import State
from hyperspace_protocol import (
    ProjectEvent,
    ProjectRef,
    ProjectRequest,
    SessionStateBody,
    SessionSummary,
    validate_project_request,
)

log = logging.getLogger("hyperspace")

# The state key of the project that the sync of a new session writes after
# the first upload: a direct launch and `attach --new` have no launch record
# on the server.
_PENDING = "launch_project:{}:{}"
# The state key of the project of a new process whose session id is not
# known yet: for example, a process of `attach --new` can have no session
# before the first message. The key holds the pid.
_PROCESS = "process_project:{}:"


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


def drop_project(state: State, harness: str, sid: str) -> None:
    """Remove the saved project of a session that the server never gets."""
    state.delete(_PENDING.format(harness, sid))


def save_process_project(
    state: State, harness: str, pid: int, started: str, project: str
) -> None:
    """Save the project that the user selected for the new process `pid`,
    which started at `started` (a value of `process_start`). The first
    session of the process gets it (`claim_process_project`)."""
    body = {"started": started, "project": project}
    state.put(_PROCESS.format(harness) + str(pid), json.dumps(body))


def claim_process_project(
    state: State, harness: str, pid: int, started: str, sid: str
) -> bool:
    """Save the project of the process `pid` for its session `sid`. Return
    True if the process had a project. A different `started` is a different
    process with the same pid: its project is removed."""
    key = _PROCESS.format(harness) + str(pid)
    saved = state.get(key)
    if not saved:
        return False
    state.delete(key)
    try:
        body = json.loads(saved)
    except ValueError:
        return False
    if body.get("started") != started:
        return False
    save_project(state, harness, sid, body["project"], "user", None)
    return True


def drop_process_project(state: State, harness: str, pid: int) -> None:
    """Remove the saved project of a process that stopped with no
    session."""
    state.delete(_PROCESS.format(harness) + str(pid))


def drop_gone_process_projects(
    state: State, harness: str, started: Callable[[int], str]
) -> None:
    """Remove the saved project of each process that stopped. `started`
    gives the start time of a pid now, as `process_start`."""
    prefix = _PROCESS.format(harness)
    for key, saved in state.items(prefix):
        pid = key[len(prefix) :]
        try:
            body = json.loads(saved)
        except ValueError:
            body = {}
        if not pid.isdigit() or body.get("started") != started(int(pid)):
            state.delete(key)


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


def move(
    api: Api,
    harness: str,
    sid: str,
    project: str,
    source_kind: str,
    note: str | None = None,
    source_session: str | None = None,
) -> ProjectEvent:
    """Write `project` (a session id or `root`) as the project of a session,
    on the latest project event of the server. Raise `ValidationError` for a
    bad request, and the errors of `Api.add_project`."""
    base = api.state(harness, sid).get("project", {}).get("seq", 0)
    body: dict[str, Any] = {
        "project": project,
        "source_kind": source_kind,
        "base_seq": base,
    }
    if note is not None:
        body["note"] = note
    if source_session and source_session != sid:
        body["source_session"] = source_session
    return api.add_project(harness, sid, validate_project_request(body))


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
    rank: Callable[[SessionSummary], int] | None = None,
) -> Tree:
    """The tree of `sessions`, each level in the sequence of `key`. A
    session whose shown project is not in the list shows at the top
    level. With `rank`, each level is first in the sequence of the counts
    of each rank in a session and the sessions under it, at each depth:
    more sessions in a lower rank come first."""
    if root is not None:
        sessions = [s for s in sessions if s["session_id"] != root["session_id"]]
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
    reachable = {s["session_id"] for _, s in tree.rows()}
    for project, rows in tree.under.items():
        lost = [s for s in rows if s["session_id"] not in reachable]
        tree.top.extend(lost)
        reachable.update(s["session_id"] for s in lost)
        tree.under[project] = [s for s in rows if s not in lost]
    if rank is not None:
        _sort_by_rollup(tree, rank)
    return tree


def request_order(s: SessionSummary) -> tuple[int, str]:
    """The oldest request in the highest priority group. Times are fixed-width UTC."""
    summary = s["state"].get("requests")
    if not summary or not summary["outstanding"]:
        return (3, "")
    if "oldest_urgent" in summary:
        return (0, summary["oldest_urgent"])
    if "oldest_blocked" in summary:
        return (1, summary["oldest_blocked"])
    return (2, summary["oldest"])


def _sort_by_rollup(tree: Tree, rank: Callable[[SessionSummary], int]) -> None:
    """Sort each level of `tree` by the counts of each rank in a session and
    its descendants, after their highest request priority and oldest time.
    Ties keep the sequence of the key of `build`."""
    sessions = [*tree.top, *(s for rows in tree.under.values() for s in rows)]
    ranks = sorted({rank(s) for s in sessions})
    counts: dict[str, tuple[tuple[int, str], tuple[int, ...]]] = {}
    for s in sessions:
        branch = [s, *tree.descendants(s["session_id"])]
        found = Counter(rank(x) for x in branch)
        counts[s["session_id"]] = (
            min(map(request_order, branch)),
            tuple(-found[r] for r in ranks),
        )
    tree.top.sort(key=lambda s: counts[s["session_id"]])
    for rows in tree.under.values():
        rows.sort(key=lambda s: counts[s["session_id"]])


# --- The brief ---------------------------------------------------------------------

# The state key of the project summary of a session: the time, the number of
# open sessions under it, and whether it is the root session.
_SUMMARY = "project_summary:{}:{}"
# A saved summary that is older than this is not used for the brief.
SUMMARY_AGE = 600.0
# The time limit of the state read for the brief.
BRIEF_TIMEOUT = 2.0


def remember(state: State, harness: str, sid: str, body: SessionStateBody) -> None:
    """Save the project summary of a state body from a server with
    `projects`."""
    if "under" not in body:
        return
    saved = {"at": time.time(), "under": body["under"], "root": is_root(body)}
    state.put(_SUMMARY.format(harness, sid), json.dumps(saved))


def summary(
    state: State,
    harness: str,
    sid: str,
    fetch: Callable[[], SessionStateBody | None],
) -> tuple[int, bool] | None:
    """The number of open sessions under a session, and whether it is the
    root session: from the saved summary if it is newer than
    `SUMMARY_AGE`, else from one state read (`fetch`). None if neither
    tells."""
    saved = state.get(_SUMMARY.format(harness, sid))
    found: dict[str, Any] | None = None
    if saved:
        try:
            found = json.loads(saved)
        except ValueError:
            found = None
    if found is None or time.time() - float(found.get("at", 0)) > SUMMARY_AGE:
        body = fetch()
        if body is None or "under" not in body:
            return None
        remember(state, harness, sid, body)
        return body["under"], is_root(body)
    return int(found.get("under", 0)), bool(found.get("root"))


def brief_line(under: int, root: bool, verb: str = "Load") -> str:
    """The line of the session brief for the root session or a session with
    open sessions under it, else "" (see "Agent guidance" in the projects
    spec). `verb` is the word of the harness for the use of a skill."""
    if not root and not under:
        return ""
    noun = "session" if under == 1 else "sessions"
    what = f"This session is the project of {under} open {noun}"
    if root:
        what += " (the root session: of all sessions with no other project)"
    return (
        f"- {what}. {verb} the skill hyperspace:projects before you change, "
        "report on, or mark done this work."
    )


def fetch_state(
    url: str, token: str, harness: str, sid: str
) -> SessionStateBody | None:
    """One read of the state of a session with a short time limit, for a
    hook. None if the server cannot be reached or does not answer."""
    api = Api(url, token, timeout=BRIEF_TIMEOUT, list_timeout=BRIEF_TIMEOUT)
    try:
        return api.state(harness, sid)
    except (ApiError, httpx.HTTPError) as exc:
        log.info("%s: no project summary: %s", sid, exc)
        return None
    finally:
        api.close()


def project_brief(cfg: Config, state: State, harness: str, sid: str, verb: str) -> str:
    """The project line of the brief of a session, or "" (`brief_line`)."""

    def fetch() -> SessionStateBody | None:
        try:
            url, token = cfg.require_server()
        except ConfigError as exc:
            log.info("%s: no project summary: %s", sid, exc)
            return None
        return fetch_state(url, token, harness, sid)

    found = summary(state, harness, sid, fetch)
    return brief_line(*found, verb=verb) if found is not None else ""
