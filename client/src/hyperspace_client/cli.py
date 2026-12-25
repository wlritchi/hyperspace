"""The `hyperspace` command."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import shlex
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import EllipsisType
from typing import Any, cast

import httpx

from hyperspace_client import (
    attach,
    credentials,
    drivers,
    hook_core,
    launch_common,
    projects,
    prompt_wire,
    reach,
    registry,
    textsync,
)
from hyperspace_client import config as config_mod
from hyperspace_client import trust as trust_mod
from hyperspace_client.api import MAX_PAGE, Api, ApiError, NotFound, ProjectConflict
from hyperspace_client.checkpoint import checkpoint
from hyperspace_client.config import Config, ConfigError
from hyperspace_client.credentials import CredentialError
from hyperspace_client.harness_api import (
    Adapter,
    Driver,
    DriverOptions,
    DriverPart,
    Harness,
    HarnessContext,
    LocalSession,
    MissingPart,
    Restorer,
    Search,
    StatusLine,
    SyncSteps,
    Trust,
    require,
)
from hyperspace_client.notices import after_sync, refresh_states
from hyperspace_client.prompt import Draft
from hyperspace_client.state import State
from hyperspace_client.status import (
    clean_note,
    drop_queue,
    printable,
    queue,
    seq,
    with_requests,
    write,
    write_outside,
)
from hyperspace_client.sync import CHUNK, Context, Syncer, register_host
from hyperspace_client.teleport import (
    TeleportError,
    fork,
    restore,
    restore_held,
    send,
)
from hyperspace_protocol import (
    CAP_CHILD_SESSIONS,
    CAP_LAUNCH,
    CAP_LIST_CURSOR,
    CAP_PROJECTS,
    CAP_REQUESTS,
    CAP_SEARCH,
    CAP_SESSION_ORIGIN,
    CAP_SESSION_STATUS,
    MAX_LAUNCH_PROMPT,
    REQUEST_KINDS,
    ROOT,
    SNIPPET_END,
    SNIPPET_START,
    STATUSES,
    Launch,
    LaunchRequest,
    ProjectEvent,
    SearchMode,
    SearchResponse,
    SessionStateBody,
    SessionSummary,
    StatusEvent,
    ValidationError,
    validate_request_change,
    validate_root_request,
    validate_session_id,
    validate_status_request,
)

log = logging.getLogger("hyperspace")
# Before logging is set up (for example, on a bad config file), a warning
# must not reach stderr: a hook prints nothing on an error.
log.addHandler(logging.NullHandler())

# Events where the hook's cwd is the session's workspace.
_START_EVENTS = ("SessionStart",)
# Events whose checkpoint also sends a heartbeat.
_HEARTBEAT_EVENTS = ("SessionStart", "SessionEnd")
# Errors that apply to the credential, not to one session, so that the next
# session of a sweep gets the same error.
CREDENTIAL_ERRORS = frozenset({"unauthorized", "forbidden", "rate_limited"})
# The longest wait for the sync lock of the current session.
STATUS_LOCK_WAIT = 10.0
# `close` of a driver part must return within this time, so that `done` does
# not wait long for the harness.
CLOSE_TIMEOUT = 30.0
# `tail` reads the end of a transcript in windows that start at this size.
TAIL_WINDOW = 512 * 1024
# The order of `ls --open`: sessions that need the user first, and sessions
# that only wait for a next task last. A `ready` with no reason is in the
# first rank.
_RANK = {
    "ready": 0,
    "working": 1,
    "waiting": 2,
    "interrupted": 3,
    "stalled": 3,
    "ready:idle": 4,
}
# The values of `ls --status`.
_LS_STATUSES = (*STATUSES, "none")
# The default of `ls --stalled-after`, in minutes.
STALLED_AFTER = 30
# The page size of `ls` with no `--limit`.
LS_LIMIT = 50
# A full session id (a UUID), which `resolve_session` does not look up as a
# prefix.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# An age of `backfill-status --since`, and its units.
_AGE = re.compile(r"(\d+(?:\.\d+)?)([smhdw])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86_400, "w": 604_800}
# The CLI's message for a timeout of a request.
TIMEOUT_MESSAGE = (
    "the server did not answer in time; it may be busy or its storage slow"
)


class Exit(Exception):
    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _setup_logging(cfg: Config, stderr: bool) -> None:
    cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(
        cfg.state_dir / "log", maxBytes=1_000_000, backupCount=2
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s")
    )
    root = logging.getLogger()
    root.addHandler(handler)
    if stderr:
        stream = logging.StreamHandler(sys.stderr)
        stream.setLevel(logging.WARNING)
        root.addHandler(stream)
    root.setLevel(logging.INFO)


def _hctx(cfg: Config, harness: Harness) -> HarnessContext:
    """The context of the parts of a harness plugin."""
    return config_mod.harness_context(cfg, harness)


def _default_files(cfg: Config) -> Adapter:
    harness = registry.get(registry.DEFAULT)
    return harness.files(_hctx(cfg, harness))


def _context(cfg: Config, state: State) -> Context:
    """The context of a command, with the adapter of the default harness."""
    url, token = cfg.require_server()
    return Context(
        api=Api(url, token),
        state=state,
        adapter=_default_files(cfg),
        host=cfg.host,
    )


def _harness_context(cfg: Config, ctx: Context, harness: Harness) -> Context:
    """The context of the adapter of `harness`, with the API and the state of
    `ctx`. `ctx` itself if it has that adapter."""
    if ctx.adapter.harness == harness.name:
        return ctx
    return Context(ctx.api, ctx.state, harness.files(_hctx(cfg, harness)), ctx.host)


def _driver(cfg: Config, harness: Harness) -> DriverPart:
    return require(harness, "driver", harness.driver)(_hctx(cfg, harness))


def _trust_part(cfg: Config, harness: Harness) -> Trust | None:
    return harness.trust(_hctx(cfg, harness)) if harness.trust is not None else None


def _trust_parts(cfg: Config, only: str | None = None) -> list[trust_mod.Part]:
    return trust_mod.parts(registry.harnesses(), lambda h: _hctx(cfg, h), only)


def _sync_steps(cfg: Config, name: str) -> SyncSteps | None:
    harness = registry.find(name)
    if harness is None or harness.sync is None:
        return None
    return harness.sync(_hctx(cfg, harness))


def _search_part(cfg: Config, name: str) -> Search | None:
    harness = registry.find(name)
    if harness is None or harness.search is None:
        return None
    return harness.search(_hctx(cfg, harness))


def resolve_workspace(
    ctx: Context, session: LocalSession, cwd: str | None, event: str | None
) -> str:
    """The workspace of a session. See "Workspace" in the spec. An adapter
    can find it in the data of its harness (`Adapter.sync_workspace`)."""
    record = ctx.state.session(session.harness, session.session_id)
    own = ctx.adapter.sync_workspace(session.session_id, record.workspace)
    if own is not None:
        return own
    moved = record.transcript is not None and record.transcript != str(
        session.transcript
    )
    if cwd and (event in _START_EVENTS or record.workspace is None or moved):
        return cwd
    if record.workspace:
        return record.workspace
    first = ctx.adapter.first_cwd(session)
    return first or cwd or str(session.transcript.parent)


def _sync_one(
    cfg: Config,
    ctx: Context,
    session: LocalSession,
    workspace: str,
) -> None:
    if cfg.excludes(workspace):
        log.info("%s: workspace %s is excluded", session.session_id, workspace)
        return
    if ctx.state.cursor(
        session.transcript, ctx.api.cache_identity
    ) is None and ctx.adapter.is_stub(session):
        # For example, the id of a background job, whose log gets a
        # conversation later (see `Adapter.is_stub`). The backup starts when
        # the log gets a conversation record.
        log.info("%s: no conversation; not backed up", session.session_id)
        return
    result = Syncer(ctx, session, workspace).run()
    # The adapter of a harness with a `restorer` part is its restorer, so
    # `after_sync` can move a copy aside. A harness with no such part keeps
    # its copy (see "The host of a mirror" in the observed sessions spec).
    plugin = registry.find(session.harness)
    after_sync(
        ctx,
        cast(Restorer, ctx.adapter),
        session,
        [b["host"] for b in result.session.get("branches", [])]
        if result.session is not None
        else None,
        can_move=plugin is None or plugin.restorer is not None,
    )
    steps = _sync_steps(cfg, session.harness)
    if steps is not None:
        steps.after_sync(ctx, session)
    search = _search_part(cfg, session.harness)
    if search is not None:
        textsync.after_sync(ctx, search, session)
    if result.uploaded:
        log.info(
            "%s: uploaded %d bytes in %d files",
            session.session_id,
            result.uploaded,
            result.files,
        )
    for error in result.errors:
        log.warning("%s: %s", session.session_id, error)


def cmd_sync(args: argparse.Namespace, cfg: Config) -> int:
    state = State(cfg.state_dir)
    ctx = _context(cfg, state)
    try:
        client, ways = reach.advertised(cfg.reach)
        register_host(ctx, client=client, reach=ways, harnesses=new_harnesses(cfg))
        if args.all:
            return _sweep(cfg, ctx, args.if_stale)
        if args.transcript is None:
            raise Exit(2, "sync needs --transcript or --all")
        session = None
        for harness in registry.harnesses():
            own = _harness_context(cfg, ctx, harness)
            session = own.adapter.session_for_transcript(Path(args.transcript))
            if session is not None:
                ctx = own
                break
        if session is None:
            log.info("not a session transcript: %s", args.transcript)
            return 0
        workspace = resolve_workspace(ctx, session, args.cwd, args.event)
        record = state.session(session.harness, session.session_id)
        record.workspace = workspace
        record.transcript = str(session.transcript)
        # Before the lock: another process can be syncing this session.
        state.save_session(record, ("workspace", "transcript"))

        def run() -> None:
            _sync_one(cfg, ctx, session, workspace)

        if args.checkpoint:
            checkpoint(
                state,
                session.harness,
                session.session_id,
                run,
                cfg.checkpoint_interval,
                wait=not args.no_wait,
            )
        else:
            with state.try_lock(session.harness, session.session_id) as locked:
                if not locked:
                    log.info("%s: another sync is running", session.session_id)
                    return 0
                run()
        if args.event in _HEARTBEAT_EVENTS:
            _hook_heartbeat(cfg, ctx, session.session_id, args.event)
        return 0
    finally:
        ctx.api.close()
        state.close()


def _hook_heartbeat(cfg: Config, ctx: Context, session_id: str, event: str) -> None:
    """Send a heartbeat at once, so that a start or an end shows with no
    wait for the launcher's next tick."""
    if launch_common.off():
        return
    harness = registry.find(ctx.adapter.harness)
    if harness is not None and harness.driver is not None:
        harness.driver(_hctx(cfg, harness)).heartbeat(ctx, session_id, event)


def _sweep(cfg: Config, ctx: Context, if_stale: float | None) -> int:
    state = ctx.state
    if if_stale is not None:
        last = state.get("last_sweep")
        if last is not None and time.time() - float(last) < if_stale:
            return 0
    state.put("last_sweep", str(time.time()))
    # A sweep syncs the sessions of each harness, also of a harness whose
    # hooks do not sync.
    found = [(h, _harness_context(cfg, ctx, h)) for h in registry.harnesses()]
    for harness, own in found:
        steps = _sync_steps(cfg, harness.name)
        if steps is not None:
            steps.before_sweep(own)
    count = 0
    for _, own in found:
        count += _sweep_sessions(cfg, own)
    for harness, own in found:
        if harness.restorer is not None:
            refresh_states(own, cast(Restorer, own.adapter))
    log.info("sweep: %d sessions", count)
    return 0


def _sweep_sessions(cfg: Config, ctx: Context) -> int:
    """Sync each session of the adapter of `ctx`. Return the number of
    sessions."""
    state = ctx.state
    count = 0
    for session in ctx.adapter.discover():
        with state.try_lock(session.harness, session.session_id) as locked:
            if not locked:
                continue
            try:
                workspace = resolve_workspace(ctx, session, None, None)
                _sync_one(cfg, ctx, session, workspace)
                count += 1
            except ApiError as exc:
                log.warning("%s: %s", session.session_id, exc)
                if exc.code in CREDENTIAL_ERRORS:
                    log.warning("sweep: stopped after %d sessions", count)
                    raise
            except httpx.HTTPError:
                # The server cannot be reached. The next session gets the
                # same error, so stop.
                raise
            except Exception as exc:  # noqa: BLE001
                # A local error (for example an unreadable file) applies
                # to this session only. Log it and continue the sweep.
                log.warning("%s: %s: %s", session.session_id, type(exc).__name__, exc)
    return count


def cmd_whoami(args: argparse.Namespace, cfg: Config) -> int:
    url, token = cfg.require_server()
    with Api(url, token) as api:
        print(json.dumps(api.whoami(), indent=2))
    print(f"token from: {cfg.token_source}", file=sys.stderr)
    return 0


def cmd_login(args: argparse.Namespace, cfg: Config) -> int:
    if not cfg.url:
        raise Exit(2, "no server URL: set HYPERSPACE_URL or `url` in config.toml")
    if args.stdin:
        token = sys.stdin.read().strip()
    elif sys.stdin.isatty():
        token = getpass.getpass("Hyperspace token: ").strip()
    else:
        raise Exit(2, "no terminal: give the token on stdin with --stdin")
    if not token:
        raise Exit(2, "no token given")
    with Api(cfg.url, token) as api:
        who = api.whoami()
    host = who.get("host")
    if host and host != cfg.host:
        print(
            f"hyperspace: this credential is for host {host!r}, but this host is "
            f"{cfg.host!r}; set `host = {json.dumps(host)}` in config.toml, or "
            "create a credential for this host",
            file=sys.stderr,
        )
    backend = credentials.store(cfg.url, token, cfg.state_dir, cfg.token_cache_ttl)
    print(f"stored the token for {host or cfg.host} in the keyring ({backend})")
    if cfg.token_source in ("environment", "file"):
        print(
            f"hyperspace: the token from the {cfg.token_source} comes first; "
            "remove it to use the keyring",
            file=sys.stderr,
        )
    return 0


def cmd_logout(args: argparse.Namespace, cfg: Config) -> int:
    if not cfg.url:
        raise Exit(2, "no server URL: set HYPERSPACE_URL or `url` in config.toml")
    in_keyring, in_cache = credentials.forget(cfg.url)
    places = [p for p, had in (("keyring", in_keyring), ("cache", in_cache)) if had]
    print(
        f"removed the token from the {' and the '.join(places)}"
        if places
        else "no token stored"
    )
    return 0


def cmd_harness_install(args: argparse.Namespace, cfg: Config) -> int:
    """Install or update the Hyperspace plugin of a harness now, also if a
    setting turns off its install by the launcher, or the user disabled the
    plugin."""
    client = launch_common.installed_version()
    if client is None:
        raise Exit(1, "the version of this client is not known")
    harness = registry.get(args.name)
    integration = require(harness, "integration", harness.integration)
    try:
        done = integration(_hctx(cfg, harness)).install(client, force=True)
    except OSError as exc:
        raise Exit(1, str(exc)) from None
    print(f"{harness.name} plugin: {done}")
    return 0


def cmd_hook(args: argparse.Namespace, cfg: Config) -> int:
    """The entry point for harness hooks: the hook's JSON is on stdin. A hook
    must never fail the session, so this always exits 0."""
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            body = cast(dict[str, Any], payload)
            harness = registry.get(args.harness)
            text = hook_core.handle(harness, body, cfg, notices=args.notices)
            if text:
                print(text)
    except Exception as exc:  # noqa: BLE001
        log.warning("hook: %s: %s", type(exc).__name__, exc)
    return 0


def _print_table(rows: list[list[str]]) -> None:
    if not rows:
        return
    rows = [[printable(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())


def _time(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def _age(seconds: float) -> str:
    for size, unit in ((86_400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return f"{max(0, int(seconds))}s"


def _event_label(event: StatusEvent | None) -> str:
    if event is None:
        return "-"
    return ":".join(
        str(x) for x in (event["status"], event.get("reason"), event.get("wake")) if x
    )


def status_label(state: SessionStateBody, now: float, stalled_after: float) -> str:
    """The STATUS column: the status, or a state that combines status and
    liveness (see "Liveness" in the session status spec)."""
    return with_requests(_execution_label(state, now, stalled_after), state)


def _execution_label(state: SessionStateBody, now: float, stalled_after: float) -> str:
    event = state.get("status")
    live = state.get("liveness")
    label = _event_label(event)
    if live is not None and event is not None:
        blocked = live.get("close_blocked")
        if event["status"] == "done" and blocked:
            return f"done, not closed: {blocked}"
        if event["status"] == "working" and live["state"] == "stopped":
            return "interrupted"
        last = state.get("last_append")
        if (
            event["status"] == "working"
            and live["state"] == "live"
            and last is not None
            and now - _time(last) > stalled_after
        ):
            return "stalled"
    if live is not None and live["state"] == "unknown":
        return f"{label}, unknown since {live['since'][11:16]}"
    return label


def _rank(summary: SessionSummary, label: str) -> int:
    word = label.split(",", 1)[0]
    if word == "-":
        return 5
    status, _, rest = word.partition(":")
    reason = rest.partition(":")[0]
    return _RANK.get(f"{status}:{reason}", _RANK.get(status, 6))


def _note(summary: SessionSummary) -> str:
    event = summary["state"].get("status")
    note = (event or {}).get("note") or (summary.get("excerpt") or "")
    lines = note.strip().splitlines()
    return lines[0][:80] if lines else ""


def status_row(
    s: SessionSummary, now: float, stalled_after: float
) -> tuple[int, float, list[str]]:
    """The sort key and the cells of a row of `ls --open`: session, status,
    where, age, title and note."""
    state = s["state"]
    label = status_label(state, now, stalled_after)
    if state.get("wake_request") is not None:
        label += ", wake pending"
    live = state.get("liveness")
    lease = state["lease"]
    host = (
        live["host"]
        if live is not None and live["state"] == "live"
        else lease.get("host", "-")
    )
    last = state.get("last_append")
    when = _time(last) if last else 0.0
    return (
        _rank(s, label),
        -when,
        [
            s["session_id"],
            label,
            f"{host}:{s['metadata'].get('workspace', '-')}",
            _age(now - when) if last else "-",
            (s["metadata"].get("title") or "")[:40],
            _note(s),
        ],
    )


def _print_status_table(sessions: list[SessionSummary], stalled_after: float) -> None:
    now = time.time()
    rows = [
        (projects.request_order(s), status_row(s, now, stalled_after)) for s in sessions
    ]
    rows.sort(key=lambda r: (r[0], r[1][:2]))
    header = ["SESSION", "STATUS", "WHERE", "AGE", "TITLE", "NOTE"]
    _print_table([header] + [row[2] for _, row in rows])


def cmd_ls(args: argparse.Namespace, cfg: Config) -> int:
    url, token = cfg.require_server()
    if args.tree and not args.open:
        raise Exit(2, "--tree needs --open")
    with_status = args.open or bool(args.status)
    filters: dict[str, str | list[str]] = {
        "harness": args.harness or "",
        "host": args.host or "",
        "workspace": args.workspace or "",
        "title": args.title or "",
        "open": "1" if args.open else "",
        # Repeated parameters: a server before comma-separated values also
        # accepts them.
        "status": list(dict.fromkeys(args.status or [])),
    }
    with Api(url, token) as api:
        if with_status:
            api.require_capability(CAP_SESSION_STATUS)
        if not args.all and api.has_capability(CAP_CHILD_SESSIONS):
            filters["top_level"] = "1"
        if args.tree:
            require_projects(api)
            sessions, root = api.sessions_and_root(args.limit, **filters)
            if args.json:
                if root is not None and not any(
                    s["session_id"] == root["session_id"] for s in sessions
                ):
                    sessions.insert(0, root)
                print(json.dumps(sessions, indent=2))
            else:
                _print_tree(sessions, root, args.stalled_after * 60)
            return 0
        if (
            args.open
            and not args.json
            and not args.all_pages
            and api.has_capability(CAP_REQUESTS)
        ):
            # An older request can be outside the first page of recent activity.
            sessions = sorted(
                api.all_sessions(None, **filters), key=projects.request_order
            )[: args.limit or LS_LIMIT]
        elif args.all_pages:
            sessions = list(api.all_sessions(args.limit, **filters))
            if len(sessions) >= MAX_PAGE and not api.has_capability(CAP_LIST_CURSOR):
                print(
                    "hyperspace: the server cannot page the list; "
                    f"only the newest {MAX_PAGE} sessions are shown",
                    file=sys.stderr,
                )
        else:
            sessions = api.sessions(**filters, limit=str(args.limit or LS_LIMIT))
    if args.json:
        print(json.dumps(sessions, indent=2))
        return 0
    if with_status:
        _print_status_table(sessions, args.stalled_after * 60)
        return 0
    rows = [["SESSION", "LEASE", "STATE", "LAST ACTIVE", "WORKSPACE", "TITLE"]]
    for s in sessions:
        lease = s["state"]["lease"]
        last = s.get("last_placement")
        rows.append(
            [
                s["session_id"],
                f"{lease['state']}:{lease.get('host', '-')}",
                s["state"]["state"],
                (last["last_seen"][:16] if last else "-"),
                s["metadata"].get("workspace", "-"),
                (s["metadata"].get("title") or "")[:50],
            ]
        )
    _print_table(rows)
    return 0


def cmd_show(args: argparse.Namespace, cfg: Config) -> int:
    url, token = cfg.require_server()
    with Api(url, token) as api:
        if args.session == ROOT:
            args.session = resolve_session(api, ROOT)[1]
        harness = harness_of(api, args.session)
        manifest = api.manifest(harness, args.session)
        with_projects = not args.json and api.has_capability(CAP_PROJECTS)
        project_state = api.state(harness, args.session) if with_projects else None
        under = _sessions_under(api, args.session) if with_projects else []
        children = (
            list(api.all_sessions(harness=harness, parent=args.session))
            if not args.json and api.has_capability(CAP_CHILD_SESSIONS)
            else []
        )
        # A session can start a session of another harness.
        started = (
            list(api.all_sessions(origin=args.session))
            if not args.json and api.has_capability(CAP_SESSION_ORIGIN)
            else []
        )
    if args.json:
        print(json.dumps(manifest, indent=2))
        return 0
    meta = manifest["metadata"]
    state = manifest["state"]
    lease = state["lease"]
    print(f"session   {manifest['session_id']}")
    print(f"title     {printable(meta.get('title', '-'))}")
    for link in ("parent", "origin"):
        linked = meta.get("links", {}).get(link)
        if linked:
            print(f"{link:<9} {printable(linked)}")
    info = project_state.get("project") if project_state is not None else None
    if project_state is not None and info is not None:
        if info.get("root"):
            print("project   none: this is the root session")
        else:
            print(f"project   {_project_label(info['project'])} [{info['rule']}]")
        shown = projects.ref_label(project_state.get("shown_under"))
        print(printable(f"shown     under {shown}"))
        via = project_state.get("via")
        if via is not None:
            print(
                printable(f"via       {projects.ref_label(via)} ({via['session_id']})")
            )
    automation = meta.get("automation")
    if automation:
        print(f"automation {printable(automation)}")
    print(f"state     {state['state']}")
    status = state.get("status")
    if status is not None:
        print(f"status    {_status_line(status, state)}")
    elif state.get("requests"):
        print(f"status    {with_requests('-', state)}")
    print(f"lease     {lease['state']} {lease.get('host', '')} since {lease['since']}")
    liveness = state.get("liveness")
    if liveness is not None:
        print(
            f"liveness  {liveness['state']} {liveness.get('host', '')}"
            f" since {liveness['since']}"
        )
    print("placements:")
    for p in manifest["placements"]:
        print(f"  {p['first_seen'][:16]}  {p['cause']:<8} {p['host']}:{p['workspace']}")
    for f in manifest["files"]:
        if f["kind"] == "log" and f["path"] == "transcript.jsonl":
            print("transcript branches:")
            for g in f["generations"]:
                mark = "*" if g["id"] == f["active"] else " "
                parent = (
                    f" from {g['parent']}@{g.get('fork_offset')}"
                    if "parent" in g
                    else ""
                )
                print(
                    f" {mark} {g['id']}  {g['cause']:<8} {g['host']:<12} "
                    f"len {g['length']}  activity {g['activity']}{parent}"
                )
    branches = state.get("branches", [])
    if branches:
        print("conflicting branches:")
        for b in branches:
            print(f"  {b['generation']}  {b['host']}  activity {b['activity']}")
    if children:
        print("child sessions:")
        for child in children:
            meta = child["metadata"]
            line = (
                f"  {child['session_id']}  {meta.get('automation', '-')}  "
                f"{(meta.get('first_timestamp') or '-')[:16]}  "
                f"{(meta.get('title') or '')[:50]}"
            )
            print(printable(line.rstrip()))
    if under:
        print("sessions under it:")
        _print_short(under)
    if started:
        print("started sessions:")
        for s in started:
            meta = s["metadata"]
            status = s["state"].get("status")
            line = (
                f"  {s['session_id']}  {status['status'] if status else '-'}  "
                f"{(meta.get('first_timestamp') or '-')[:16]}  "
                f"{(meta.get('title') or '')[:50]}"
            )
            print(printable(line.rstrip()))
    return 0


def current_harness() -> str:
    """The harness that runs this command (see "The current session" in the
    harness plugins spec), else the default harness."""
    found = registry.current()
    return found[0].name if found else registry.DEFAULT


def _in_session() -> bool:
    return registry.current() is not None


def _current(state: State | None = None) -> str | None:
    """The session whose log the harness process of this command writes.
    The harness can resolve the id of its variable to a different session
    (`Harness.resolve_current`), for example the own id of a background
    job. `state` then helps. None if no variable is set, or if the harness
    does not know the session."""
    found = registry.current()
    if found is None:
        return None
    harness, current = found
    try:
        validate_session_id(current.session_id)
    except ValidationError as exc:
        raise Exit(2, f"{current.variable}: {exc}") from None
    if harness.resolve_current is None:
        return current.session_id
    return harness.resolve_current(current.session_id, state)


def _resolves() -> bool:
    """True if the harness of the current session resolves its id, and so
    can need the client state."""
    found = registry.current()
    return found is not None and found[0].resolve_current is not None


def _session_variable() -> str:
    """The session variable of the default harness, for messages."""
    harness = registry.find(registry.DEFAULT)
    if harness is None or not harness.session_vars:
        return "the session variable"
    return harness.session_vars[0]


def _current_for(cfg: Config) -> str | None:
    """The current session. Opens the client state to find the sessions that
    continued in the id."""
    if not _resolves():
        return _current()
    state = State(cfg.state_dir)
    try:
        return _current(state)
    finally:
        state.close()


def _origin(state: State) -> str | None:
    """The origin of a launch: the current session. None if no session
    variable is set. If the session of this background job is not known, the
    launch still occurs, with no origin and a warning."""
    if not _resolves():
        return _current()
    origin = _current(state)
    if origin is None:
        print(
            "hyperspace: the session of this background job is not known; "
            "the new session gets no origin",
            file=sys.stderr,
        )
    return origin


def _target(session: str | None, current: str | None | EllipsisType = ...) -> str:
    """The session to act on: the argument, else the current session
    (`current`; `...` gets it from the environment)."""
    if not session:
        session = _current() if current is ... else current
    if not session and _resolves():
        raise Exit(
            2,
            "give a session id; the session of this background job is not known",
        )
    if not session:
        raise Exit(2, f"give a session id; {_session_variable()} is not set")
    try:
        return validate_session_id(session)
    except ValidationError as exc:
        raise Exit(2, str(exc)) from None


def _targets(
    sessions: list[str], by_user: bool, current: str | None | EllipsisType = ...
) -> list[str]:
    """The sessions for a status command: the arguments, else the current
    session. In a backfill turn, only the current session, not as the user."""
    if current is ...:
        current = _current()
    sids = [_target(s) for s in sessions] or [_target(None, current)]
    if os.environ.get(launch_common.SELF_ONLY_ENV) == "1" and (
        by_user or sids != [current]
    ):
        raise Exit(
            2,
            "in a backfill turn, set only the status of this session, "
            "with no --by-user",
        )
    return sids


def _request(
    status: str,
    sid: str,
    *,
    reason: str | None,
    wake: str | None,
    note: str | None,
    by_user: bool,
    current: str | None | EllipsisType = ...,
) -> dict[str, Any]:
    """An explicit status write from the CLI. The source is the agent when
    the command runs in a harness session, unless `by_user` is set.
    `current` is the current session; `...` gets it from the environment."""
    if current is ...:
        current = _current()
    if status == "ready" and reason is None:
        reason = "idle"
    agent = _in_session() and not by_user
    body: dict[str, Any] = {
        "status": status,
        "source_kind": "agent" if agent else "user",
        "explicit": True,
        "base_seq": 0,
    }
    if reason is not None:
        body["reason"] = reason
    if wake is not None:
        body["wake"] = wake
    note = clean_note(note)
    if note is not None:
        body["note"] = note
    if current and current != sid:
        body["source_session"] = current
    try:
        validate_status_request(body)
    except ValidationError as exc:
        raise Exit(2, str(exc)) from None
    del body["base_seq"]
    return body


def harness_of(api: Api, sid: str, current: str | None = None) -> str:
    """The harness of a session: the harness of this command for the current
    session, else the first harness of which the server has the session.
    The default harness if the server has none, so that the request after
    this one gives the error."""
    if current is not None and sid == current:
        return current_harness()
    for harness in registry.names():
        try:
            api.manifest(harness, sid)
        except NotFound:
            continue
        return harness
    return registry.DEFAULT


def set_status(
    ctx: Context,
    sid: str,
    request: dict[str, Any],
    harness: str = registry.DEFAULT,
) -> StatusEvent | None:
    """Write an explicit status. For the current session, hold its sync lock,
    replace any queued write, and save the write as the declaration of the
    turn. The Stop hook then keeps this status. If a sync holds the lock for
    longer than a short wait, queue the write for that sync. Return the event,
    or None if the write was dropped or queued."""
    state = ctx.state
    if sid != _current(state) or harness != current_harness():
        return write_outside(ctx, harness, sid, request)
    with state.lock(harness, sid, STATUS_LOCK_WAIT) as locked:
        # A sync that holds the lock can send the queued write now. Read the
        # queue before the record, as a hook does (see `status.on_hook`).
        queued = state.wanted_status(harness, sid)
        record = state.session(harness, sid)
        if not locked:
            want = {**request, "base_seq": seq(record.status)}
            queue(state, harness, sid, want, queued)
            state.set_declared(harness, sid, request)
            return None
        drop_queue(state, harness, sid)
        try:
            event = write(ctx, harness, sid, request, seq(record.status), record)
        except NotFound:
            # The server does not have the session yet. The next sync sends
            # the write.
            state.want_status(harness, sid, {**request, "base_seq": 0})
            event = None
        state.set_declared(harness, sid, request)
        return event


def _status_line(event: StatusEvent, state: SessionStateBody | None = None) -> str:
    source = event["source"]
    by = f"{source['kind']} on {source['host']}"
    if "session_id" in source:
        by += f" (session {source['session_id']})"
    note = event.get("note")
    note = f": {note}" if note else ""
    label = _event_label(event)
    if state is not None:
        label = with_requests(label, state)
    return printable(f"{label}{note} [{by}, {event['received'][:16]}]")


def _write_all(
    cfg: Config, sids: list[str], request: dict[str, Any], args: argparse.Namespace
) -> int:
    def run(ctx: Context, _: Adapter) -> int:
        ctx.api.require_capability(CAP_SESSION_STATUS)
        failed = 0
        current = _current(ctx.state)
        done = request["status"] == "done" and ctx.api.has_capability(CAP_PROJECTS)
        for sid in sids:
            harness = harness_of(ctx.api, sid, current)
            under = _under_count(ctx.api, harness, sid) if done else 0
            event = set_status(ctx, sid, request, harness)
            if event is None and ctx.state.wanted_status(harness, sid):
                print(f"{sid}: queued {request['status']} until the next sync")
            elif event is None:
                current_event = ctx.api.state(harness, sid).get("status")
                print(
                    f"{sid}: not changed; the status is "
                    f"{_status_line(current_event) if current_event else 'unset'}",
                    file=sys.stderr,
                )
                failed += 1
            elif getattr(args, "json", False):
                print(json.dumps(event))
            else:
                print(f"{sid}: {_status_line(event)}")
            if event is not None and under:
                _print_heir(ctx.api, harness, sid, under)
            if event is not None and event["status"] == "done":
                _close_done(cfg, ctx, harness, sid)
        return 1 if failed else 0

    return _with_context(cfg, run)


def _close_done(cfg: Config, ctx: Context, harness: str, sid: str) -> None:
    """After a `done` write, close the session in the harness if the driver
    part of its plugin can (see "Close after done" in the observed sessions
    spec). The exit code does not change, because the mark is written."""
    plugin = registry.find(harness)
    if plugin is None or plugin.driver is None:
        return
    try:
        part = _driver(cfg, plugin)
        if part.close is None or part.unavailable() is not None:
            return
        reason = part.close(_harness_context(cfg, ctx, plugin), sid, CLOSE_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        log.warning("%s: close: %s: %s", sid, type(exc).__name__, exc)
        reason = f"{type(exc).__name__}: {exc}"
    if reason:
        print(printable(f"{sid}: done; not closed: {reason}"), file=sys.stderr)


def _under_count(api: Api, harness: str, sid: str) -> int:
    """The number of open sessions that show under a session, or 0 if the
    server cannot tell."""
    try:
        return api.state(harness, sid).get("under", 0)
    except (ApiError, httpx.HTTPError):
        return 0


def _print_heir(api: Api, harness: str, sid: str, count: int) -> None:
    """After `done`: tell the agent where the sessions under the session
    show now (see "Commands" in the projects spec)."""
    try:
        heir = api.state(harness, sid).get("heir")
    except (ApiError, httpx.HTTPError):
        return
    sessions = (
        "1 open session now shows" if count == 1 else f"{count} open sessions now show"
    )
    print(printable(f"{sessions} under {projects.ref_label(heir)}"))


def cmd_status(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    (sid,) = _targets([args.session] if args.session else [], args.by_user, current)
    if args.status is None:
        url, token = cfg.require_server()
        with Api(url, token) as api:
            api.require_capability(CAP_SESSION_STATUS)
            state = api.state(harness_of(api, sid, current), sid)
        if args.json:
            print(json.dumps(state, indent=2))
            return 0
        event = state.get("status")
        print(
            _status_line(event, state) if event else with_requests("no status", state)
        )
        live = state.get("liveness")
        if live is not None:
            print(f"liveness  {live['state']} on {live['host']} since {live['since']}")
            blocked = live.get("close_blocked")
            if blocked:
                print(f"not closed: {blocked}")
        return 0
    request = _request(
        args.status,
        sid,
        reason=args.reason,
        wake=args.wake,
        note=args.note,
        by_user=args.by_user,
        current=current,
    )
    return _write_all(cfg, [sid], request, args)


def cmd_done(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    sids = _targets(args.sessions, args.by_user, current)
    code = 0
    for sid in sids:
        request = _request(
            "done",
            sid,
            reason=None,
            wake=None,
            note=args.note,
            by_user=args.by_user,
            current=current,
        )
        code = max(code, _write_all(cfg, [sid], request, args))
    return code


def cmd_reopen(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    (sid,) = _targets([args.session], args.by_user, current)
    request = _request(
        "ready",
        sid,
        reason="idle",
        wake=None,
        note=args.note,
        by_user=args.by_user,
        current=current,
    )
    return _write_all(cfg, [sid], request, args)


def _read_range(
    api: Api,
    sid: str,
    generation: str,
    start: int,
    end: int,
    harness: str = registry.DEFAULT,
) -> bytes:
    """Bytes `start` to `end` of a transcript generation. The server returns
    at most its body limit for one read, from the start of the range, so read
    in chunks until the range is complete."""
    parts: list[bytes] = []
    offset = start
    while offset < end:
        part = api.read_log(harness, sid, generation, offset, min(offset + CHUNK, end))
        if not part:
            raise Exit(1, f"{sid}: the server returned no bytes at offset {offset}")
        parts.append(part)
        offset += len(part)
    return b"".join(parts)


def tail(
    api: Api,
    sid: str,
    turns: int,
    harness: str = registry.DEFAULT,
    cfg: Config | None = None,
) -> str:
    """The last `turns` turns of the active branch of a session's
    transcript. Read only the end of the transcript, in growing windows. A
    harness with no `tail` part uses the part of the default harness."""
    found = registry.find(harness)
    if found is None or found.tail is None:
        found = registry.get(registry.DEFAULT)
    part = require(found, "tail", found.tail)(_hctx(cfg or Config(), found))
    manifest = api.manifest(harness, sid)
    logs = [f for f in manifest["files"] if f["kind"] == "log"]
    name = part.log([f["path"] for f in logs])
    entry = next((f for f in logs if f["path"] == name), None)
    if entry is None or entry["kind"] != "log":
        raise Exit(1, f"{sid} has no transcript on the server")
    active = entry["active"]
    length = next(g["length"] for g in entry["generations"] if g["id"] == active)
    window = TAIL_WINDOW
    while True:
        start = max(0, length - window)
        data = _read_range(api, sid, active, start, length, harness)
        # The first record of a window is incomplete, so a window must hold
        # one prompt more than the turns to show.
        if start == 0 or part.prompts(data) > turns:
            break
        window *= 4
    if start:
        data = data[data.find(b"\n") + 1 :]
    return part.format_tail(data, turns)


def cmd_tail(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    url, token = cfg.require_server()
    with Api(url, token) as api:
        if args.session == ROOT:
            harness, sid = resolve_session(api, ROOT)
        else:
            sid = _target(args.session) if args.session else _target(None, current)
            harness = harness_of(api, sid, current)
        print(printable(tail(api, sid, args.n, harness, cfg)))
    return 0


# --- Search --------------------------------------------------------------------------------


def snippet_text(text: str, bold: bool) -> str:
    """A snippet of the search for the terminal: the match in bold, or with
    no mark."""
    on, off = ("\x1b[1m", "\x1b[0m") if bold else ("", "")
    head, _, rest = text.partition(SNIPPET_START)
    match, _, tail = rest.partition(SNIPPET_END)
    if not rest:
        return printable(text)
    return f"{printable(head)}{on}{printable(match)}{off}{printable(tail)}"


def cmd_search(args: argparse.Namespace, cfg: Config) -> int:
    url, token = cfg.require_server()
    with Api(url, token) as api:
        api.require_capability(CAP_SEARCH)
        body = api.search(
            args.query, "text" if args.text else "hybrid", args.limit, args.harness
        )
    if args.json:
        print(json.dumps(body, indent=2))
        return 0
    return print_search(body, args.text)


def print_search(body: SearchResponse, text_only: bool) -> int:
    """Print the results of a search: one line for each session, and its
    snippets under it."""
    if not body["results"]:
        print("no sessions match", file=sys.stderr)
        return 1
    now = time.time()
    bold = sys.stdout.isatty()
    rows = [["SESSION", "MATCH", "STATUS", "AGE", "TITLE"]]
    for result in body["results"]:
        _, _, cells = status_row(result["session"], now, STALLED_AFTER * 60)
        rows.append([cells[0], result["match"], cells[1], cells[3], cells[4]])
    widths = [max(len(printable(r[i])) for r in rows) for i in range(len(rows[0]))]
    for i, row in enumerate(rows):
        print(
            "  ".join(
                printable(c).ljust(w) for c, w in zip(row, widths, strict=True)
            ).rstrip()
        )
        if i == 0:
            continue
        for snippet in body["results"][i - 1]["snippets"]:
            print(f"    {snippet['role']}: {snippet_text(snippet['text'], bold)}")
    if not body["semantic"] and not text_only:
        print("(no semantic search on this server yet)", file=sys.stderr)
    return 0


def cmd_backfill_search(args: argparse.Namespace, cfg: Config) -> int:
    filters: dict[str, str | list[str]] = {}
    if args.since:
        try:
            age = parse_age(args.since)
        except ValueError as exc:
            raise Exit(2, str(exc)) from None
        since = datetime.now(UTC) - timedelta(seconds=age)
        filters["since"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    harnesses = [
        h
        for h in registry.harnesses()
        if h.search is not None and (args.harness is None or h.name == args.harness)
    ]
    if not harnesses:
        raise Exit(2, "no harness plugin gives the text for search")
    url, token = cfg.require_server()
    with Api(url, token) as api:
        sent, sessions = backfill_search(api, cfg, harnesses, filters, args.dry_run)
    verb = "would send" if args.dry_run else "sent"
    print(
        f"{verb} the text of {sent} log bytes in {sessions} sessions", file=sys.stderr
    )
    return 0


def backfill_search(
    api: Api,
    cfg: Config,
    harnesses: Sequence[Harness],
    filters: dict[str, str | list[str]],
    dry_run: bool,
) -> tuple[int, int]:
    """Send the text of the sessions of `harnesses` that the server has no
    text of. Return the number of log bytes and of sessions."""
    api.require_capability(CAP_SEARCH)
    sent = sessions = 0
    for harness in harnesses:
        hctx = _hctx(cfg, harness)
        search = require(harness, "search", harness.search)(hctx)
        files = harness.files(hctx)
        for summary in api.all_sessions(None, harness=harness.name, **filters):
            sid = summary["session_id"]
            count = _backfill_session(api, search, files, harness.name, sid, dry_run)
            if count:
                sessions += 1
                sent += count
                print(f"{sid}: {count} bytes", file=sys.stderr)
    return sent, sessions


def _backfill_session(
    api: Api,
    search: Search,
    files: Adapter,
    harness: str,
    sid: str,
    dry_run: bool,
) -> int:
    """Send the text of the logs of one session that the server has no text
    of. Return the number of log bytes."""
    try:
        coverage = api.text_coverage(harness, sid)
    except NotFound:
        return 0
    total = 0
    for gen, info in coverage.items():
        if not search.indexed(info["path"]):
            continue
        start = (
            info["end"]
            if info["extractor"] == search.extractor
            else info["fork_offset"]
        )
        if start >= info["length"]:
            continue
        total += info["length"] - start
        if dry_run:
            continue
        path = info["path"]
        target = textsync.Target(
            harness,
            sid,
            gen,
            info["length"],
            lambda a, b, gen=gen: _read_range(api, sid, gen, a, b, harness),
            lambda data, path=path: files.commit_boundary(path, data),
        )
        try:
            textsync.send(api, search, target, start)
        except ApiError as exc:
            if exc.status == 429:
                raise
            log.warning("%s: generation %s: %s", sid, gen, exc)
    return total


# --- Projects ------------------------------------------------------------------------------


def require_projects(api: Api) -> None:
    """Refuse a command of the projects spec on a server without
    `projects`."""
    if not api.has_capability(CAP_PROJECTS):
        raise Exit(
            1,
            f"the server does not support projects (capability {CAP_PROJECTS}); "
            "upgrade the server",
        )


def resolve_session(
    api: Api, value: str, current: str | None = None
) -> tuple[str, str]:
    """The harness and the id of a session that the user names: `root` (the
    root session), a session id, or the start of the id of an open
    session."""
    if value == ROOT:
        require_projects(api)
        root = api.root()["root"]
        if root is None:
            raise Exit(
                1, "the account has no root session; set one with `hyperspace root SID`"
            )
        return root["harness"], root["session_id"]
    try:
        validate_session_id(value)
    except ValidationError as exc:
        raise Exit(2, str(exc)) from None
    if current is not None and value == current:
        return current_harness(), value
    if not _UUID.fullmatch(value):
        found = {
            s["session_id"]: s["harness"]
            for s in api.all_sessions(None, open="1")
            if s["session_id"].startswith(value)
        }
        if value in found:
            return found[value], value
        if len(found) == 1:
            sid, harness = next(iter(found.items()))
            return harness, sid
        if len(found) > 1:
            raise Exit(2, f"more than one open session matches {value}")
    harness = harness_of(api, value)
    try:
        api.state(harness, value)
    except NotFound:
        raise Exit(1, f"no session matches {value}") from None
    return harness, value


def _source(by_user: bool) -> str:
    """The source kind of a write from the CLI: the agent when the command
    runs in a harness session, unless `by_user` is set."""
    return "agent" if _in_session() and not by_user else "user"


def _project_label(project: str) -> str:
    return "root (the root session)" if project == ROOT else project


def _path_up(api: Api, state: SessionStateBody) -> list[str]:
    """The labels of the shown projects up from a session, to the top
    level."""
    out: list[str] = []
    seen: set[str] = set()
    ref = state.get("shown_under")
    while ref is not None and ref["session_id"] not in seen and len(out) < 64:
        seen.add(ref["session_id"])
        out.append(f"{projects.ref_label(ref)} ({ref['session_id'][:8]})")
        try:
            ref = api.state(ref["harness"], ref["session_id"]).get("shown_under")
        except NotFound:
            break
    return out


def _sessions_under(api: Api, sid: str) -> list[SessionSummary]:
    """The open sessions that show directly under `sid`."""
    return [
        s
        for s in api.all_sessions(None, open="1", top_level="1")
        if projects.shown_under(s) == sid
    ]


def _print_project(api: Api, harness: str, sid: str, as_json: bool) -> None:
    state = api.state(harness, sid)
    if as_json:
        fields = ("project", "shown_under", "via", "under", "heir")
        body: dict[str, Any] = dict(state)
        print(json.dumps({k: body[k] for k in fields if k in body}, indent=2))
        return
    info = state.get("project")
    if info is None:
        raise Exit(1, "the server gave no project fields")
    print(f"session   {sid}")
    if info.get("root"):
        print("project   none: this is the root session")
    else:
        print(f"project   {_project_label(info['project'])} [{info['rule']}]")
    event = info.get("event")
    if event is not None:
        print(f"          {_project_event_line(event)}")
    shown = projects.ref_label(state.get("shown_under"))
    print(printable(f"shown     under {shown}"))
    via = state.get("via")
    if via is not None:
        print(printable(f"via       {projects.ref_label(via)} ({via['session_id']})"))
    path = _path_up(api, state)
    if path:
        print(printable(f"path      {' > '.join(path)}"))
    under = _sessions_under(api, sid)
    if under:
        print(f"under it  {len(under)} open sessions:")
        _print_short(under)


def _project_event_line(event: ProjectEvent) -> str:
    source = event["source"]
    by = f"{source['kind']} on {source['host']}"
    if "session_id" in source:
        by += f" (session {source['session_id']})"
    note = event.get("note")
    note = f": {note}" if note else ""
    return printable(f"set by {by}, {event['received'][:16]}{note}")


def _print_short(sessions: list[SessionSummary]) -> None:
    for s in sessions:
        status = s["state"].get("status")
        line = (
            f"  {s['session_id']}  {status['status'] if status else '-'}  "
            f"{(s['metadata'].get('title') or '')[:50]}"
        )
        print(printable(line.rstrip()))


def _move(
    api: Api,
    targets: list[tuple[str, str]],
    project: str,
    note: str | None,
    by_user: bool,
    current: str | None,
) -> int:
    """Write `project` as the project of each target. Return the exit
    code."""
    failed = 0
    for harness, sid in targets:
        try:
            projects.move(
                api, harness, sid, project, _source(by_user), clean_note(note), current
            )
        except ValidationError as exc:
            raise Exit(2, str(exc)) from None
        except ProjectConflict:
            print(f"{sid}: not moved: another writer moved it first", file=sys.stderr)
            failed += 1
            continue
        except ApiError as exc:
            if exc.code not in ("cycle", "root", "not_found"):
                raise
            why = "the project is not a session that this host can read"
            if exc.code != "not_found":
                why = exc.detail or exc.code
            print(f"{sid}: not moved: {why}", file=sys.stderr)
            failed += 1
            continue
        after = api.state(harness, sid)
        print(
            printable(
                f"{sid}: project {_project_label(project)}; shows under "
                f"{projects.ref_label(after.get('shown_under'))}"
            )
        )
    return 1 if failed else 0


def cmd_request(args: argparse.Namespace, cfg: Config) -> int:
    """List requests or submit one event. Never retry against a newer revision."""
    current = _current_for(cfg)
    url, token = cfg.require_server()
    with Api(url, token) as api:
        api.require_capability(CAP_REQUESTS)
        if args.operation == "list" and args.all_sessions:
            if args.view != "open":
                raise Exit(2, "--all-sessions lists outstanding requests only")
            found = [
                {"harness": s["harness"], "session_id": s["session_id"], **event}
                for s in api.all_sessions()
                if s["state"].get("requests")
                for event in api.requests(s["harness"], s["session_id"])
            ]
            found.sort(
                key=lambda e: (
                    0
                    if e["state"] == "open" and e["details"]["priority"] == "urgent"
                    else 1
                    if "blocks" in e["details"]
                    else 2,
                    e["created"],
                )
            )
            print(json.dumps(found, indent=2))
            return 0
        harness, sid = resolve_session(
            api, args.session or _target(None, current), current
        )
        if args.operation == "list":
            print(json.dumps(list(api.requests(harness, sid, args.view)), indent=2))
            return 0
        if os.environ.get(launch_common.SELF_ONLY_ENV) == "1":
            raise Exit(2, "a status backfill cannot change requests")
        event_id = args.event_id if args.event_id is not None else uuid.uuid4().hex
        body: dict[str, Any] = {
            "operation": args.operation,
            "event_id": event_id,
            "request_id": getattr(args, "request_id", event_id),
            "base_revision": getattr(args, "revision", 0),
        }
        if args.operation in ("create", "amend"):
            body["details"] = {
                k: v
                for k, v in vars(args).items()
                if k in ("kind", "prompt", "choices", "context", "priority", "blocks")
                and v is not None
            }
        else:
            for field in ("text", "choice"):
                if getattr(args, field, None) is not None:
                    body[field] = getattr(args, field)
        try:
            change = validate_request_change(body)
        except ValidationError as exc:
            raise Exit(2, str(exc)) from None
        try:
            receipt = api.change_request(harness, sid, change)
        except (httpx.HTTPError, ApiError) as exc:
            if isinstance(exc, ApiError) and exc.status < 500:
                raise
            raise Exit(
                1,
                f"submission unconfirmed. Retry the same command with --event-id {event_id} ({_error_message(exc)})",
            ) from None
        print(json.dumps(receipt, indent=2))
        return 0


def cmd_project(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    url, token = cfg.require_server()
    with Api(url, token) as api:
        require_projects(api)
        targets = [resolve_session(api, s, current) for s in args.session or []]
        if not targets:
            sid = _target(None, current)
            targets = [(harness_of(api, sid, current), sid)]
        if args.project is None:
            for harness, sid in targets:
                _print_project(api, harness, sid, args.json)
            return 0
        project = (
            ROOT
            if args.project == ROOT
            else resolve_session(api, args.project, current)[1]
        )
        return _move(api, targets, project, args.note, args.by_user, current)


def cmd_adopt(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    project = _target(None, current)
    url, token = cfg.require_server()
    with Api(url, token) as api:
        require_projects(api)
        targets = [resolve_session(api, s, current) for s in args.sessions]
        return _move(api, targets, project, args.note, args.by_user, current)


def cmd_root(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    url, token = cfg.require_server()
    with Api(url, token) as api:
        require_projects(api)
        body = api.root()
        if args.session is not None:
            sid = resolve_session(api, args.session, current)[1]
            request: dict[str, Any] = {
                "session_id": sid,
                "source_kind": _source(args.by_user),
                "base_seq": body["seq"],
            }
            if current and current != sid:
                request["source_session"] = current
            try:
                body = api.set_root(validate_root_request(request))
            except ApiError as exc:
                if exc.code != "stale_root":
                    raise
                raise Exit(1, "another writer set the root first; try again") from None
        if args.json:
            print(json.dumps(body, indent=2))
            return 0
        root = body["root"]
        if root is None:
            print("no root session")
            return 0
        print(printable(f"{root['session_id']}  {root.get('title') or ''}".rstrip()))
        event = body.get("event")
        if event is not None:
            source = event["source"]
            by = f"{source['kind']} on {source['host']}"
            if "session_id" in source:
                by += f" (session {source['session_id']})"
            print(printable(f"set by {by}, {event['received'][:16]}"))
    return 0


def _launch_project(
    api: Api, args: argparse.Namespace, origin: str | None
) -> str | None:
    """The project of a launch with `--project` or `--sibling`, or None."""
    if args.project is None and not args.sibling:
        return None
    if args.project is not None and args.sibling:
        raise Exit(1, "--project cannot have --sibling")
    if not api.has_capability(CAP_PROJECTS):
        print(
            f"hyperspace: the server does not support projects (capability "
            f"{CAP_PROJECTS}); the new session gets the default project",
            file=sys.stderr,
        )
        return None
    if args.sibling:
        if origin is None:
            raise Exit(1, "--sibling needs a current session")
        info = api.state(current_harness(), origin).get("project", {})
        return ROOT if info.get("root") else info.get("project", ROOT)
    if args.project == ROOT:
        return ROOT
    return resolve_session(api, args.project, origin)[1]


def _print_tree(
    sessions: list[SessionSummary],
    root: SessionSummary | None,
    stalled_after: float,
) -> None:
    """`ls --open --tree`: the status table, with each session under its
    shown project."""
    now = time.time()
    cells = {
        s["session_id"]: status_row(s, now, stalled_after)
        for s in [*sessions, *([root] if root else [])]
    }
    tree = projects.build(
        sessions,
        root,
        lambda s: cells[s["session_id"]][:2],
        lambda s: cells[s["session_id"]][0],
    )
    header = ["SESSION", "STATUS", "WHERE", "AGE", "TITLE", "NOTE"]
    rows = [header]
    for depth, s in tree.rows():
        row = list(cells[s["session_id"]][2])
        row[0] = "  " * depth + row[0]
        if root is not None and s["session_id"] == root["session_id"]:
            row[4] = "[root] " + row[4]
        via = s["state"].get("via")
        if via is not None:
            row[5] = f"via {projects.ref_label(via)[:30]}" + (
                f" · {row[5]}" if row[5] else ""
            )
        rows.append(row)
    _print_table(rows)


def cmd_attach(args: argparse.Namespace, cfg: Config) -> int:
    state = State(cfg.state_dir)
    ctx = _context(cfg, state)
    cwd = str(Path.cwd().resolve())
    stalled_after = STALLED_AFTER * 60
    if args.read_prompt and not (
        args.new and args.no_remote and args.harness and args.workspace
    ):
        raise Exit(1, "--read-prompt needs --new --no-remote --workspace and --harness")
    if args.model and not args.read_prompt:
        raise Exit(1, "--model needs --read-prompt")
    if args.new and args.session:
        raise Exit(1, "--new cannot have a session")
    if not args.new and (args.host or args.workspace or args.harness or args.project):
        raise Exit(1, "--host, --workspace, --harness and --project need --new")
    if args.new and args.no_remote and args.host not in (None, cfg.host):
        raise Exit(1, "--no-remote cannot start a session on a different host")
    try:
        ctx.api.require_capability(CAP_SESSION_STATUS)
        filters: dict[str, str | list[str]] = {"open": "1"}
        # A session id names the session, also a child session.
        if (
            not args.all
            and not args.session
            and ctx.api.has_capability(CAP_CHILD_SESSIONS)
        ):
            filters["top_level"] = "1"

        tree_mode = ctx.api.has_capability(CAP_PROJECTS)
        recent_done = 0 if args.new else cfg.attach_recent_done
        # The full id of a session that is not in the lists, for example an
        # older `done` session. Remote attach gives the full id.
        named = args.session if args.session and _UUID.fullmatch(args.session) else None

        def open_sessions() -> list[SessionSummary]:
            if not tree_mode:
                return list(ctx.api.all_sessions(None, **filters))
            found, root = ctx.api.sessions_and_root(None, **filters)
            # The root row shows also when the root session is `done`.
            if root is not None and not any(
                s["session_id"] == root["session_id"] for s in found
            ):
                found.insert(0, root)
            return found

        def sessions() -> list[SessionSummary]:
            found = open_sessions()
            if recent_done:
                done_filters = {k: v for k, v in filters.items() if k != "open"}
                done = ctx.api.sessions(
                    **done_filters, status="done", limit=str(recent_done)
                )
                # A session that became `done` between the two reads, or the
                # root row, shows once.
                seen = {s["session_id"] for s in found}
                found += [s for s in done if s["session_id"] not in seen]
            if named is not None and not any(s["session_id"] == named for s in found):
                summary = _session_summary(ctx.api, named)
                if summary is not None:
                    found.append(summary)
            return found

        def hosts() -> list[dict[str, Any]]:
            return [] if args.no_remote else ctx.api.hosts()

        def remotes_of(
            records: Sequence[Mapping[str, Any]],
        ) -> dict[str, reach.Remote]:
            if args.no_remote:
                return {}
            return reach.remotes(
                records,
                cfg.attach_hosts,
                cfg.attach_via,
                cfg.host,
                shutil.which,
                cfg.attach_ssh,
            )

        def remotes() -> dict[str, reach.Remote]:
            return remotes_of(hosts())

        here = _attach_drivers(cfg, ctx, cwd)
        source = attach.Source(
            state,
            here,
            cfg.host,
            attach.SAVED_LIST.format(
                ctx.api.cache_identity, json.dumps(filters, sort_keys=True)
            ),
            sessions,
            hosts,
            remotes_of,
        )
        load = source.load

        def cells(s: SessionSummary) -> attach.Cells:
            return status_row(s, time.time(), stalled_after)

        actions = attach.Actions(
            ctx,
            here,
            cwd,
            no_remote=args.no_remote,
            kube_context=cfg.attach_kube_context,
            remotes=remotes,
            harnesses=new_harnesses(cfg),
            trust=lambda name: _trust_part(cfg, registry.get(name)),
        )
        # `attach --new` can end before it settles a new session, for example
        # when an SSH connection breaks.
        for driver in here.values():
            driver.settle(None)
        if args.new:
            if not attach.on_terminal():
                raise Exit(2, "--new needs a terminal")
            # A workspace with no host is a workspace on this host.
            host = args.host or (cfg.host if args.workspace else None)
            project = args.project
            if project is not None and project != ROOT:
                require_projects(ctx.api)
                project = resolve_session(ctx.api, project)[1]
            if args.read_prompt:
                try:
                    draft = Draft(
                        cfg.host,
                        args.harness,
                        args.workspace,
                        project or ROOT,
                        args.model or "",
                        prompt_wire.receive(),
                    )
                    message, _ = actions.send(draft, prompt_wire.acknowledge)
                except (EOFError, KeyboardInterrupt):
                    raise Exit(1, "cancelled") from None
                except ValueError as exc:
                    raise Exit(1, str(exc)) from None
            elif args.no_remote and args.workspace:
                # The destination of a remote start with no first message.
                message, _ = actions.new(
                    load, host, args.workspace, args.harness, project
                )
            else:
                message, _ = actions.compose(
                    lambda: attach.rows(open_sessions(), {}, cfg.host),
                    host,
                    args.workspace,
                    args.harness,
                    project,
                )
            if message:
                raise Exit(1, message)
            return 0
        if args.session == ROOT:
            args.session = resolve_session(ctx.api, ROOT)[1]
        if args.session:
            found = [r for r in load() if r.session_id.startswith(args.session)]
            if not found:
                raise Exit(
                    1, f"no open or recently done session matches {args.session}"
                )
            if len(found) > 1:
                raise Exit(2, f"more than one session matches {args.session}")
            message = actions.message(found[0]) or actions.do(found[0])
            if message:
                raise Exit(1, message)
            return 0
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            _print_status_table(open_sessions(), stalled_after)
            raise Exit(2, "the list needs a terminal")

        def last_turns(sid: str) -> str:
            try:
                return printable(tail(ctx.api, sid, 3, harness_of(ctx.api, sid), cfg))
            except Exit as exc:
                return exc.message

        def search(query: str, mode: SearchMode) -> SearchResponse:
            return ctx.api.search(query, mode)

        return attach.Picker(
            load,
            actions,
            cells,
            last_turns,
            tree_mode=tree_mode,
            saved=source.saved,
            search=search if ctx.api.has_capability(CAP_SEARCH) else None,
            rows_of=source.rows_of,
        ).run()
    finally:
        ctx.api.close()
        state.close()


def _session_summary(api: Api, sid: str) -> SessionSummary | None:
    """The summary of the session `sid` in the form of the session list, or
    None if the server does not have it."""
    for harness in registry.names():
        try:
            manifest = api.manifest(harness, sid)
        except NotFound:
            continue
        summary: SessionSummary = {
            "harness": manifest["harness"],
            "session_id": manifest["session_id"],
            "metadata": manifest["metadata"],
            "state": manifest["state"],
        }
        if manifest["placements"]:
            summary["last_placement"] = manifest["placements"][-1]
        return summary
    return None


def _attach_drivers(cfg: Config, ctx: Context, cwd: str) -> dict[str, Driver]:
    """The driver of each harness that this host can run, for `attach`. As
    in the launcher, the default harness has no check."""
    out: dict[str, Driver] = {}
    for plugin in registry.harnesses():
        if plugin.driver is None:
            continue
        part = plugin.driver(_hctx(cfg, plugin))
        if plugin.name != registry.DEFAULT and part.unavailable() is not None:
            continue
        driver = part.make(
            _harness_context(cfg, ctx, plugin),
            DriverOptions(launches=cfg.launches, workspace=cwd, interactive=True),
        )
        driver.max_sessions = _local_limit(cfg, driver.config_dir)[0]
        out[plugin.name] = driver
    return out


def parse_age(text: str) -> float:
    """Seconds from an age such as `30d`, `12h` or `90m`."""
    match = _AGE.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"not an age: {text!r} (examples: 30d, 12h, 90m)")
    return float(match[1]) * _UNITS[match[2]]


def cmd_backfill_status(args: argparse.Namespace, cfg: Config) -> int:
    try:
        since = parse_age(args.since)
    except ValueError as exc:
        raise Exit(2, str(exc)) from None
    if args.rate <= 0:
        raise Exit(2, "--rate must be more than 0")

    harness = registry.get(registry.DEFAULT)
    backfill = require(harness, "backfill", harness.backfill)(_hctx(cfg, harness))

    def run(ctx: Context, _: Adapter) -> int:
        ctx.api.require_capability(CAP_SESSION_STATUS)
        now = time.time()
        selection = backfill.select(
            ctx,
            since,
            now,
            retry=args.retry,
            limit=args.limit,
            excluded=cfg.excludes,
        )
        skipped = ", ".join(
            f"{reason} {count}" for reason, count in sorted(selection.skipped.items())
        )
        if args.dry_run:
            rows = [["SESSION", "AGE", "WORKSPACE", "TITLE"]]
            for c in selection.candidates:
                rows.append(
                    [
                        c.session.session_id,
                        _age(now - c.modified),
                        c.workspace,
                        c.title[:50],
                    ]
                )
            _print_table(rows)
            print(f"{len(selection.candidates)} sessions to message")
            if skipped:
                print(f"skipped: {skipped}")
            return 0
        if skipped:
            print(f"skipped: {skipped}")
        results = backfill.run(
            ctx,
            selection.candidates,
            rate=args.rate,
            timeout=args.timeout,
            report=lambda line: print(line, flush=True),
        )
        print(
            ", ".join(f"{k} {v}" for k, v in sorted(results.items())) or "nothing to do"
        )
        return 0

    return _with_context(cfg, run)


def cmd_grant(args: argparse.Namespace, cfg: Config) -> int:
    url, token = cfg.require_server()
    with Api(url, token) as api:
        api.grant(registry.DEFAULT, args.session, args.to)
    print(f"granted {args.session} to {args.to}")
    return 0


def _print_launch(item: Launch, as_json: bool) -> None:
    """Print a launch, without its prompt even if the server sends it."""
    record = {k: v for k, v in item.items() if k != "prompt"}
    if as_json:
        print(json.dumps(record))
        return
    fields = ["launch", "state", "host", "caller", "created", "updated"]
    fields.append("session" if item["state"] == "started" else "reason")
    for field in fields:
        if field in record:
            print(f"{field + ':':<9} {printable(str(record[field]))}")


def _read_brief(path: Path) -> str:
    """Read the file on the caller's host, also for a remote launch."""
    try:
        with path.open(encoding="utf-8") as stream:
            # Only final line breaks can follow a prompt at the limit.
            prompt = stream.read(MAX_LAUNCH_PROMPT).rstrip("\r\n")
            extra = any(
                chunk.strip("\r\n") for chunk in iter(lambda: stream.read(8192), "")
            )
    except UnicodeDecodeError:
        raise Exit(1, f"{path} is not a UTF-8 file") from None
    except OSError as exc:
        raise Exit(1, f"cannot read brief file {path}: {exc.strerror}") from None
    if extra or len(prompt.encode()) > MAX_LAUNCH_PROMPT or "\x00" in prompt:
        raise Exit(1, f"prompt must be at most {MAX_LAUNCH_PROMPT} bytes, with no NUL")
    return prompt


def _launch_prompt(args: argparse.Namespace) -> str:
    """The first message of a launch."""
    if args.brief_file is not None:
        if args.prompt is not None or args.stdin:
            raise Exit(1, "give only one of a prompt, --stdin or --brief-file")
        prompt = _read_brief(args.brief_file)
    elif args.stdin:
        if args.prompt is not None:
            raise Exit(1, "give a prompt or --stdin, not both")
        prompt = sys.stdin.read().rstrip("\r\n")
    elif args.prompt is not None:
        return str(args.prompt)
    else:
        raise Exit(1, "a prompt is required")
    if not prompt.strip():
        raise Exit(1, "a prompt is required")
    return prompt


def cmd_launch(args: argparse.Namespace, cfg: Config) -> int:
    state = State(cfg.state_dir)
    ctx = _context(cfg, state)
    # A follow-up runs in the harness of its caller (see "Follow-ups from an
    # agy session" in the agy plugin spec).
    harness: str = args.harness or current_harness()
    args.harness = harness
    try:
        here = (args.host or cfg.host) == cfg.host
        if args.trust and (args.show or args.cancel):
            raise Exit(1, "--trust cannot have --show or --cancel")
        if args.trust and not here:
            raise Exit(
                1,
                "--trust needs a launch on this host: the trust must be on the "
                "target host",
            )
        if args.show or args.cancel:
            if args.show and args.cancel:
                raise Exit(1, "--show cannot have --cancel")
            if args.prompt is not None or args.stdin or args.brief_file is not None:
                option = "--show" if args.show else "--cancel"
                raise Exit(1, f"{option} cannot have a prompt")
            ctx.api.require_capability(CAP_LAUNCH)
            if args.show:
                shown = ctx.api.get_launch(harness, args.show)
                _print_launch(shown, args.json)
                return 0
            item = ctx.api.cancel_launch(harness, args.cancel)
        else:
            # Check the input before --trust can change the workspace settings.
            prompt = _launch_prompt(args)
            if here:
                _check_trust(args, cfg)
                if "launch" not in ctx.api.whoami().get("scopes", []):
                    return _direct_launch(args, cfg, ctx, prompt)
            ctx.api.require_capability(CAP_LAUNCH)
            body: LaunchRequest = {
                "host": args.host or cfg.host,
                "prompt": prompt,
                "request": uuid.uuid4().hex,
            }
            for key in ("workspace", "model", "effort", "name"):
                value = getattr(args, key)
                if value is not None:
                    body[key] = value
            origin = _origin(state)
            project = _launch_project(ctx.api, args, origin)
            if project is not None:
                body["project"] = project
            if origin:
                # A server without `session-origin` ignores `origin`.
                link = (
                    "origin" if ctx.api.has_capability(CAP_SESSION_ORIGIN) else "parent"
                )
                body[link] = origin
            try:
                response = ctx.api.launch(harness, body)
            except httpx.TransportError:
                response = ctx.api.launch(harness, body)
            lid = response["launch"]
            print(lid, file=sys.stderr)
            if args.wait and response["verdict"] == "queued":
                print("queued", file=sys.stderr)
            local_pass = (
                body["host"] == cfg.host
                and response["verdict"] == "queued"
                and cfg.launches
            )
            if local_pass:
                plugin = registry.get(harness)
                driver = _driver(cfg, plugin).make(
                    _harness_context(cfg, ctx, plugin),
                    DriverOptions(workspace=str(Path.cwd().resolve())),
                )
                limit, source = _local_limit(cfg, driver.config_dir)
                driver.max_sessions = limit
                capped = False
                try:
                    capped = drivers.Ticker(
                        driver, trust=_trust_part(cfg, plugin)
                    ).launch_pending(lid)
                except Exception as exc:  # noqa: BLE001
                    log.error("launch %s: local pass: %s", lid, exc)
                try:
                    ctx.api.cancel_launch(harness, lid)
                except ApiError as exc:
                    if exc.status != 409:
                        raise
                else:
                    noun = plugin.process_noun
                    why = (
                        f": this host is at its limit of {limit} {noun} "
                        f"processes (launcher_max_sessions of {source}), and no "
                        "launcher on it takes launches"
                        if capped
                        else ""
                    )
                    print(f"not started{why}; launch was cancelled", file=sys.stderr)
            item = ctx.api.get_launch(harness, lid)
            while args.wait and item["state"] not in ("started", "failed", "cancelled"):
                time.sleep(1)
                try:
                    item = ctx.api.get_launch(harness, lid)
                except httpx.TransportError as exc:
                    log.warning("launch %s: poll: %s", lid, exc)
        if args.json:
            print(json.dumps(item))
        elif args.wait and item["state"] in ("started", "failed", "cancelled"):
            print(item.get("session") or item.get("reason") or "cancelled")
        else:
            print(item["launch"])
        return 1 if item["state"] in ("failed", "cancelled") and not args.cancel else 0
    finally:
        ctx.api.close()
        state.close()


def _check_trust(args: argparse.Namespace, cfg: Config) -> None:
    """Before a launch on this host: raise Exit if the harness of the launch
    does not trust the workspace, and the command has no --trust. With
    --trust, trust the workspace first. See "Launch" in the workspace trust
    spec."""
    workspace = args.workspace or str(Path.cwd().resolve())
    if not (os.path.isabs(workspace) and os.path.isdir(workspace)):
        # The checks of the launch give the reason.
        return
    plugin = registry.get(args.harness)
    part = _trust_part(cfg, plugin)
    if part is None or part.ensure(workspace):
        return
    found = _trust_parts(cfg)
    if plugin.name not in {p.harness.name for p in found}:
        found.append(trust_mod.Part(plugin, part))
    if not args.trust:
        names = [p.name for p in found]
        raise Exit(
            1, trust_mod.refusal(plugin.display_name, part.effects, workspace, names)
        )
    lines, ok = trust_mod.grant(found, workspace)
    for line in lines:
        print(line, file=sys.stderr)
    if not ok:
        raise Exit(1, "not started: the workspace could not be trusted")


def cmd_trust(args: argparse.Namespace, cfg: Config) -> int:
    """Trust a workspace in each installed harness, or check it. See
    "`hyperspace trust`" in the workspace trust spec."""
    workspace = str(Path(args.workspace or ".").resolve())
    if not os.path.isdir(workspace):
        raise Exit(1, f"{workspace} is not a directory")
    found = _trust_parts(cfg, args.harness)
    if not found:
        if args.harness:
            raise Exit(1, f"the plugin of harness {args.harness} has no trust part")
        raise Exit(1, "no installed harness has a trust mechanism")
    lines, ok = (trust_mod.check if args.check else trust_mod.grant)(found, workspace)
    for line in lines:
        print(line)
    return 0 if ok else 1


def _local_limit(cfg: Config, config_dir: Path) -> tuple[int, str]:
    """Return the process limit for a local launch, and its source. Use the
    limit of the launcher that runs on this host for the harness config
    directory. If none runs, use the limit in this command's configuration.
    So a limit in the environment of a launcher service also applies to a
    local launch."""
    found = launch_common.running_limit(cfg.state_dir, cfg.host, config_dir)
    if found is not None:
        return found, "the running launcher"
    return cfg.launcher_max_sessions, "the client configuration"


def _direct_launch(
    args: argparse.Namespace, cfg: Config, ctx: Context, prompt: str
) -> int:
    """Start the session in this process, with no launch record. See the
    direct launch spec."""
    item: LaunchRequest = {"host": cfg.host, "prompt": prompt}
    for key in ("workspace", "model", "effort", "name"):
        value = getattr(args, key)
        if value is not None:
            item[key] = value
    origin = _origin(ctx.state)
    if origin:
        item["origin"] = origin
    project = _launch_project(ctx.api, args, origin)
    print("direct launch: no launch record", file=sys.stderr)
    cwd = str(Path.cwd().resolve())
    plugin = registry.get(args.harness)
    driver = _driver(cfg, plugin)
    missing = driver.direct_unavailable()
    if missing is not None:
        raise Exit(1, f"this host cannot run {plugin.process_noun} sessions: {missing}")
    made = driver.make(
        _harness_context(cfg, ctx, plugin),
        DriverOptions(launches=cfg.launches, workspace=cwd),
    )
    made.max_sessions = _local_limit(cfg, made.config_dir)[0]
    result = drivers.Ticker(made, trust=_trust_part(cfg, plugin)).launch_direct(item)
    record: dict[str, str] = {"state": "started" if result.session else "failed"}
    record["host"] = cfg.host
    for key in ("session", "job", "reason"):
        value = getattr(result, key)
        if value is not None:
            record[key] = value
    if result.session and project is not None:
        projects.save_project(
            ctx.state,
            args.harness,
            result.session,
            project,
            _source(False),
            origin,
        )
    if args.json:
        print(json.dumps(record))
    elif result.session:
        print(result.session)
    else:
        job = f" (job {result.job})" if result.job else ""
        print(f"hyperspace: not started{job}: {result.reason}", file=sys.stderr)
    return 0 if result.session else 1


def cmd_launcher(args: argparse.Namespace, cfg: Config) -> int:
    if launch_common.off():
        return 0
    # Before the wait for the server, which can be long.
    at_start = launch_common.installation()
    state = State(cfg.state_dir)
    try:
        if args.close_job:
            ctx = _context(cfg, state)
            try:
                close = _driver(cfg, registry.get(registry.DEFAULT)).close_job
                if close is None:
                    raise Exit(1, "the default harness has no background jobs")
                close(ctx, args.close_job)
            finally:
                ctx.api.close()
            return 0
        stay = args.stay or args.runner
        if args.runner:
            log.warning(
                "launcher: --runner is deprecated; use --stay --resume-held "
                "(see the launcher options spec)"
            )
        names = _launcher_harnesses(args, cfg, stay)
        if not names:
            if not args.if_absent:
                raise Exit(1, "the configuration permits no harness of --harness")
            return 0
        return _run_drivers(args, cfg, state, names, stay, at_start)
    finally:
        state.close()


def _warn_removed(cfg: Config) -> None:
    if not cfg.removed_options:
        return
    names = " and ".join(cfg.removed_options)
    hint = (
        " A plugin that needs a value must read it from its own configuration"
        if {"launcher_env", "launcher_secret_env"} & set(cfg.removed_options)
        else ""
    )
    log.warning(
        "launcher: config.toml has %s, which a release removed; the "
        "launcher ignores %s.%s",
        names,
        "them" if len(cfg.removed_options) > 1 else "it",
        hint,
    )


def new_harnesses(cfg: Config) -> list[str]:
    """The harnesses that `attach --new` can start on this host: those that
    the `harnesses` setting permits, that have a driver, and whose program
    the host has (see the attach new harness spec)."""
    allowed = cfg.harnesses if cfg.harnesses is not None else registry.names()
    out: list[str] = []
    for h in registry.harnesses():
        if h.name not in allowed or h.driver is None:
            continue
        if h.driver(_hctx(cfg, h)).unavailable() is not None:
            continue
        out.append(h.name)
    return out


def _launcher_harnesses(args: argparse.Namespace, cfg: Config, stay: bool) -> list[str]:
    """The drivers of this launcher: those of `--harness`, else all with
    `--stay`, else the default harness (the launcher of its session start
    hook); only those that the `harnesses` setting permits."""
    names = registry.names()
    wanted: list[str] = args.harness or (names if stay else [registry.DEFAULT])
    allowed = cfg.harnesses if cfg.harnesses is not None else names
    return [h for h in names if h in wanted and h in allowed]


def _run_drivers(
    args: argparse.Namespace,
    cfg: Config,
    state: State,
    names: list[str],
    stay: bool,
    at_start: launch_common.Installation | None,
) -> int:
    """Run a launcher with the drivers of `names` (see "Harness drivers in
    the launcher" in the agy sessions spec). It takes the host locks before
    it connects to the server."""
    ctx = _context(cfg, state)
    ctx.api.list_timeout = launch_common.LIST_TIMEOUT
    options = DriverOptions(
        resume_held=args.resume_held or args.runner,
        stay=stay,
        launches=cfg.launches,
        max_sessions=cfg.launcher_max_sessions,
        launcher=True,
        workspace=str(Path.cwd().resolve()),
    )
    # The launcher of the session start hook has only the default harness. It
    # does not check that the host can run the harness: the sessions of the
    # hook run, and they need the heartbeat.
    default_only = names == [registry.DEFAULT]
    slots: list[drivers.Slot] = []
    for name in names:
        plugin = registry.find(name)
        if plugin is None or plugin.driver is None:
            continue
        part = plugin.driver(_hctx(cfg, plugin))

        def make(plugin: Harness = plugin, part: DriverPart = part) -> drivers.Ticker:
            integration = (
                plugin.integration(_hctx(cfg, plugin)) if plugin.integration else None
            )
            return drivers.Ticker(
                part.make(_harness_context(cfg, ctx, plugin), options),
                integration,
                launch_common.installed_version,
                trust=_trust_part(cfg, plugin),
            )

        check = None if default_only else part.unavailable
        slots.append(drivers.Slot(name, part.config_dir, check, make))
    group = drivers.Group(
        slots,
        cfg.state_dir,
        cfg.host,
        cfg.heartbeat_interval,
        None if stay else cfg.launcher_idle_exit,
        stays=stay,
        max_sessions=cfg.launcher_max_sessions,
        before_tick=lambda: _refresh_token(cfg, ctx),
        at_start=at_start,
    )
    try:
        group.check()
        if not group.running():
            if args.if_absent:
                return 0
            raise Exit(
                1,
                "a launcher already runs for this host"
                if default_only
                else "no driver started: a launcher already runs for this host, "
                "or the host has no harness",
            )
        _warn_removed(cfg)
        # A runner's main process must not stop when the server is not
        # available for a short time at its start.
        if not launch_common.connect(
            ctx,
            retry=stay,
            advertised=reach.advertised(cfg.reach),
            harnesses=new_harnesses(cfg),
        ):
            log.warning("launcher: the server does not support liveness")
            return 0
        code = group.run()
        if code == launch_common.RESTART:
            # The new process opens the state database again.
            ctx.api.close()
            state.close()
            launch_common.reexec(group.locks)
        return code
    finally:
        ctx.api.close()
        group.close()


def _refresh_token(cfg: Config, ctx: Context) -> None:
    """Read the token cache again. Each read keeps the cache alive (see
    "Credentials" in the spec), and a new login takes effect."""
    if cfg.token_source not in ("cache", "keyring") or cfg.url is None:
        return
    try:
        found = credentials.find(
            cfg.url, cfg.state_dir, cfg.token_cache_ttl, "cache-only"
        )
    except CredentialError as exc:
        log.info("launcher: token cache: %s", exc)
        return
    if found is None or found[0] == cfg.token:
        return
    where = "the token cache" if found[1] == "cache" else "the keyring"
    try:
        config_mod.check_token(found[0], where)
    except ConfigError as exc:
        # Keep the current token. A bad token makes each request fail.
        log.warning("launcher: %s", exc)
        return
    cfg.token = found[0]
    list_timeout = ctx.api.list_timeout
    ctx.api.close()
    ctx.api = Api(cfg.url, found[0], list_timeout=list_timeout)


def _with_context(cfg: Config, fn: Callable[[Context, Adapter], int]) -> int:
    state = State(cfg.state_dir)
    ctx = _context(cfg, state)
    try:
        return fn(ctx, ctx.adapter)
    except TeleportError as exc:
        raise Exit(3, str(exc)) from None
    finally:
        ctx.api.close()
        state.close()


def cmd_teleport(args: argparse.Namespace, cfg: Config) -> int:
    def run(ctx: Context, _: Adapter) -> int:
        harness = harness_of(ctx.api, args.session)
        # If the server does not have the session (`harness_of` then gives the
        # default harness), use the harness that has a local copy of it.
        if harness == registry.DEFAULT and not _restorer(
            cfg, ctx, harness
        ).find_transcripts(args.session):
            for other in registry.harnesses():
                if other.name != harness and _restorer(
                    cfg, ctx, other.name
                ).find_transcripts(args.session):
                    harness = other.name
                    break
        plugin = registry.get(harness)
        # Check for the restorer before the send, because the send moves the
        # local copy aside with it.
        require(plugin, "restorer", plugin.restorer)
        own = _harness_context(cfg, ctx, plugin)
        print(send(own, cast(Restorer, own.adapter), args.session, args.to))
        return 0

    return _with_context(cfg, run)


def _exec_resume(argv: list[str], workspace: str) -> None:
    os.chdir(workspace)
    os.execvp(argv[0], argv)


def _restorer(cfg: Config, ctx: Context, harness: str) -> Restorer:
    """The restorer of `harness`. A harness with no plugin gets the restorer
    of the default harness, so that the request to the server gives the
    error."""
    plugin = registry.find(harness) or registry.get(registry.DEFAULT)
    return require(plugin, "restorer", plugin.restorer)(_hctx(cfg, plugin))


def cmd_restore(args: argparse.Namespace, cfg: Config) -> int:
    workspace = str(Path(args.cwd or os.getcwd()).resolve())

    def run(ctx: Context, _: Adapter) -> int:
        if args.held:
            return _restore_all_held(cfg, ctx, workspace)
        if args.session is None:
            raise Exit(2, "restore needs a session id, or --held")
        adapter = _restorer(cfg, ctx, harness_of(ctx.api, args.session))
        result = restore(
            ctx,
            adapter,
            args.session,
            workspace,
            steal=args.steal,
            force=args.force,
            tool_results=not args.no_tool_results,
        )
        print(
            f"restored {result.files} files of {result.session_id} into "
            f"{result.transcript.parent}"
        )
        if result.skipped:
            print(f"skipped: {', '.join(result.skipped)}")
        if result.children:
            print(f"restored child sessions: {', '.join(result.children)}")
        for failed in result.failed_children:
            print(f"child session not restored: {failed}")
        argv = adapter.resume_argv(result.session_id)
        if args.resume:
            _exec_resume(argv, workspace)
        print(f"next: cd {workspace} && {shlex.join(argv)}")
        return 0

    return _with_context(cfg, run)


def _restore_all_held(cfg: Config, ctx: Context, workspace: str) -> int:
    """Restore the held sessions of each harness that the configuration
    permits."""
    allowed = cfg.harnesses if cfg.harnesses is not None else registry.names()
    for harness in registry.harnesses():
        if harness.name in allowed and harness.restorer is not None:
            _restore_held(ctx, _restorer(cfg, ctx, harness.name), workspace)
    return 0


def _restore_held(ctx: Context, adapter: Restorer, workspace: str) -> int:
    result = restore_held(ctx, adapter, workspace)
    print(f"restored {result.restored} {adapter.harness} sessions")
    return 0


def cmd_fork(args: argparse.Namespace, cfg: Config) -> int:
    workspace = str(Path(args.cwd or os.getcwd()).resolve())

    def run(ctx: Context, _: Adapter) -> int:
        adapter = _restorer(cfg, ctx, harness_of(ctx.api, args.session))
        result = fork(ctx, adapter, args.session, workspace, args.branch)
        print(f"forked {result.old_id} ({result.generation}) as {result.new_id}")
        argv = adapter.resume_argv(result.new_id)
        if args.resume:
            _exec_resume(argv, workspace)
        print(f"next: cd {workspace} && {shlex.join(argv)}")
        return 0

    return _with_context(cfg, run)


def _status_values(value: str) -> list[str]:
    """The statuses in one `ls --status` value: a comma-separated list."""
    values = [v.strip() for v in value.split(",") if v.strip()]
    invalid = [v for v in values if v not in _LS_STATUSES]
    if invalid or not values:
        raise argparse.ArgumentTypeError(
            f"invalid status {value!r}; use one or more of {', '.join(_LS_STATUSES)}"
        )
    return values


class _Version(argparse.Action):
    """Print the client version and exit. Read the version only when the
    option is used, to keep the start of the CLI fast for hooks."""

    def __init__(self, option_strings: list[str], dest: str, help: str) -> None:
        super().__init__(option_strings, dest, nargs=0, help=help)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        print(f"{parser.prog} {launch_common.installed_version() or 'unknown'}")
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hyperspace", description=__doc__)
    parser.add_argument(
        "--version", action=_Version, help="show the client version and exit"
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="hook mode: do not ask for a passphrase; log errors to the state "
        "directory and exit 0 (a launcher with --stay exits non-zero)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "launch",
        help="start a new session on a host, or show or cancel a launch",
    )
    p.add_argument("prompt", nargs="?", help="the first message of the session")
    p.add_argument(
        "--stdin",
        action="store_true",
        help="read the prompt from stdin",
    )
    p.add_argument(
        "--brief-file",
        type=Path,
        metavar="PATH",
        help="read the prompt from a local UTF-8 file instead of a prompt argument or --stdin",
    )
    p.add_argument(
        "--host", help="the host to start the session on (default: this host)"
    )
    p.add_argument(
        "--workspace",
        help="the absolute path of the session's directory on the host "
        "(default: the launcher's workspace)",
    )
    p.add_argument(
        "--harness",
        choices=registry.names(),
        help="the program that runs the session (default: the harness of the "
        f"current session, else {registry.DEFAULT})",
    )
    p.add_argument("--model", help="the model of the session")
    p.add_argument("--effort", help="the effort of the session")
    p.add_argument("--name", help="the display name of the job")
    p.add_argument(
        "--project",
        metavar="PROJECT",
        help="the project of the new session: a session id, a prefix, or root "
        "(default: the current session)",
    )
    p.add_argument(
        "--sibling",
        action="store_true",
        help="give the new session the project of the current session",
    )
    p.add_argument(
        "--wait",
        action="store_true",
        help="wait until the launch starts or fails, then print the session id "
        "or the reason",
    )
    p.add_argument("--json", action="store_true", help="print the launch record")
    p.add_argument(
        "--show",
        metavar="LAUNCH",
        help="print the launch: its state, host, caller, and session or reason",
    )
    p.add_argument("--cancel", metavar="LAUNCH", help="cancel a pending launch")
    p.add_argument(
        "--trust",
        action="store_true",
        help="trust the workspace in each installed harness first; only after "
        "you checked that the workspace is safe (see hyperspace trust)",
    )
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser(
        "trust",
        help="trust a workspace in each installed harness, after you checked "
        "that its agent files are safe",
    )
    p.add_argument(
        "workspace",
        nargs="?",
        help="the directory on this host (default: the current directory)",
    )
    p.add_argument(
        "--harness",
        choices=registry.names(),
        help="only this harness, also if it is not installed",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="write nothing; exit 1 if a harness does not trust the workspace",
    )
    p.set_defaults(func=cmd_trust)

    p = sub.add_parser("whoami", help="show the credential's account and host")
    p.set_defaults(func=cmd_whoami)

    p = sub.add_parser("sync", help="upload sessions to the server")
    p.add_argument("--transcript", help="the session's transcript file")
    p.add_argument("--cwd", help="the session's working directory (from the hook)")
    p.add_argument("--event", help="the hook event name")
    p.add_argument("--all", action="store_true", help="sync every local session")
    p.add_argument(
        "--if-stale",
        type=float,
        metavar="SECONDS",
        help="with --all: do nothing if the last sweep is newer than this",
    )
    p.add_argument(
        "--checkpoint",
        action="store_true",
        help="single-flight sync with a trailing run (for hooks)",
    )
    p.add_argument(
        "--no-wait",
        action="store_true",
        help="with --checkpoint: do not wait for the interval (session end)",
    )
    p.add_argument(
        "--unlock",
        action="store_true",
        help="with --quiet: the token can come from the keyring, which can ask "
        "for a passphrase (session start)",
    )
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("login", help="check a token and store it in the keyring")
    p.add_argument("--stdin", action="store_true", help="read the token from stdin")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("logout", help="remove the token from the keyring and cache")
    p.set_defaults(func=cmd_logout)

    p = sub.add_parser("ls", help="list sessions on the server")
    p.add_argument("--harness")
    p.add_argument("--host", help="sessions with a placement on this host")
    p.add_argument("--workspace")
    p.add_argument("--title", help="text in the title")
    p.add_argument(
        "--limit",
        type=int,
        help=f"the most sessions to show (default {LS_LIMIT}); "
        "with --all-pages, the size of each page",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="also show child sessions and automation, for example the "
        "sessions of security reviews",
    )
    p.add_argument(
        "--all-pages",
        action="store_true",
        help="show every matching session: read the list page by page",
    )
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--open", action="store_true", help="only sessions that are not done"
    )
    p.add_argument(
        "--tree",
        action="store_true",
        help="with --open: each session under its shown project, all pages",
    )
    p.add_argument(
        "--status",
        action="extend",
        type=_status_values,
        metavar="STATUS[,STATUS...]",
        help=f"only sessions with one of these statuses ({', '.join(_LS_STATUSES)}); "
        "comma-separated or repeatable",
    )
    p.add_argument(
        "--stalled-after",
        type=float,
        default=STALLED_AFTER,
        metavar="MINUTES",
        help="show a live working session with no append for this long as stalled",
    )
    p.set_defaults(func=cmd_ls)

    p = sub.add_parser(
        "status", help="show or set the status of a session (default: this session)"
    )
    p.add_argument("status", nargs="?", choices=["working", "waiting", "ready", "done"])
    p.add_argument("--session", help="the session (default: the current session)")
    p.add_argument("--reason", choices=["asked", "idle"], help="with ready")
    p.add_argument("--wake", choices=["local", "message"], help="with waiting")
    p.add_argument(
        "--note", help="one line: what the session waits for, or the outcome"
    )
    p.add_argument(
        "--by-user", action="store_true", help="the user sets the status, not the agent"
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser(
        "statusline", help="serve the session status in a harness footer"
    )
    p.add_argument("--harness", required=True)
    p.add_argument(
        "--note-width",
        type=int,
        default=40,
        help="maximum note width in columns (default: 40, 0 hides notes)",
    )

    p = sub.add_parser("done", help="mark sessions done (default: this session)")
    p.add_argument("sessions", nargs="*", metavar="SESSION")
    p.add_argument("--note", help="one line: the outcome")
    p.add_argument("--by-user", action="store_true")
    p.set_defaults(func=cmd_done)

    p = sub.add_parser("reopen", help="set a done session back to ready")
    p.add_argument("session")
    p.add_argument("--note", help="one line: why")
    p.add_argument("--by-user", action="store_true")
    p.set_defaults(func=cmd_reopen)

    p = sub.add_parser(
        "attach",
        help="list the open sessions, and connect the terminal to one",
    )
    p.add_argument(
        "session",
        nargs="?",
        help="a prefix of the id of an open or recently done session, or the "
        "full id of any session",
    )
    p.add_argument("--all", action="store_true", help="also show child sessions")
    p.add_argument(
        "--no-remote",
        action="store_true",
        help="for a session of a different host, show the teleport steps; "
        "do not connect to that host",
    )
    p.add_argument(
        "--new",
        action="store_true",
        help="write the first message or open a saved draft, then attach",
    )
    p.add_argument(
        "--host",
        help="with --new: initial host (default: this host)",
    )
    p.add_argument(
        "--workspace",
        help="with --new: the absolute path of the session's directory on the "
        "host (default here: current directory)",
    )
    p.add_argument(
        "--harness",
        choices=registry.names(),
        help="with --new: initial harness (default: last choice if available)",
    )
    p.add_argument(
        "--project",
        metavar="PROJECT",
        help="with --new: the project of the session: a session id, a prefix, "
        "or root (default: root)",
    )
    p.add_argument("--read-prompt", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--model", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_attach)

    p = sub.add_parser("tail", help="print the last turns of a session")
    p.add_argument("session", nargs="?")
    p.add_argument("-n", type=int, default=3, help="the number of turns (default 3)")
    p.set_defaults(func=cmd_tail)

    p = sub.add_parser(
        "search", help="find sessions by their titles, notes and transcripts"
    )
    p.add_argument("query")
    p.add_argument(
        "--text",
        action="store_true",
        help="only the text search: no ranking by meaning",
    )
    p.add_argument("--harness")
    p.add_argument("--limit", type=int, help="the most sessions (default 50)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser(
        "backfill-search",
        help="send the transcript text for search of sessions that have none",
    )
    p.add_argument("--harness")
    p.add_argument(
        "--since",
        metavar="AGE",
        help="only sessions with an append in this time, for example 30d",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="show the amount, and send nothing"
    )
    p.set_defaults(func=cmd_backfill_search)

    p = sub.add_parser(
        "backfill-status",
        help="ask each recent session on this host with no status to set one",
    )
    p.add_argument(
        "--since",
        default="30d",
        metavar="AGE",
        help="sessions whose transcript changed in this time (default 30d)",
    )
    p.add_argument(
        "--rate",
        type=float,
        default=60,
        help="the most sessions to resume each hour (default 60)",
    )
    p.add_argument("--limit", type=int, help="the most sessions to message")
    p.add_argument(
        "--timeout",
        type=float,
        default=600,
        metavar="SECONDS",
        help="stop a resume after this time (default 600)",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="list the sessions and do nothing"
    )
    p.add_argument(
        "--retry",
        action="store_true",
        help="also message sessions that an earlier run messaged",
    )
    p.set_defaults(func=cmd_backfill_status)

    p = sub.add_parser("show", help="show a session: lease, placements, branches")
    p.add_argument("session")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    requests = sub.add_parser("request", help="manage session requests (JSON output)")
    requests.set_defaults(func=cmd_request)
    operations = requests.add_subparsers(dest="operation", required=True)
    p = operations.add_parser(
        "list", help="show outstanding requests, history or pending replies"
    )
    target = p.add_mutually_exclusive_group()
    target.add_argument("--session", help="default: the current session")
    target.add_argument(
        "--all-sessions",
        action="store_true",
        help="rank outstanding requests across readable sessions",
    )
    p.add_argument("--view", choices=("open", "history", "pending"), default="open")
    for op, help_text in (
        ("create", "open a question, action or notice"),
        ("amend", "replace all details of an outstanding request"),
        ("withdraw", "withdraw an obsolete request"),
        ("acknowledge", "stop escalation and clear a notice"),
        ("respond", "answer a question with a choice, text or both"),
        ("complete", "confirm completion of an action"),
        ("resolve", "record an observation or a resolution in conversation"),
    ):
        p = operations.add_parser(op, help=help_text)
        p.add_argument("--session", help="default: the current session")
        p.add_argument("--event-id", help="reuse this id only for an identical retry")
        if op != "create":
            p.add_argument("request_id")
            p.add_argument(
                "--revision", type=int, required=True, help="the revision you saw"
            )
        if op in ("create", "amend"):
            p.add_argument("kind", choices=REQUEST_KINDS)
            p.add_argument("prompt")
            p.add_argument("--context")
            p.add_argument(
                "--choice",
                dest="choices",
                action="append",
                help="suggested answer (repeatable)",
            )
            p.add_argument("--blocks", help="which work needs this request")
            p.add_argument("--priority", choices=("normal", "urgent"), default="normal")
        else:
            p.add_argument(
                "--text", required=op == "resolve", help="answer, comment or reason"
            )
            if op == "respond":
                p.add_argument("--choice", help="one of the suggested answers")

    p = sub.add_parser(
        "project",
        help="show the project of a session, or move sessions to a project",
    )
    p.add_argument(
        "project",
        nargs="?",
        metavar="PROJECT",
        help="the new project: a session id, a prefix, or root",
    )
    p.add_argument(
        "--session",
        action="append",
        metavar="SID",
        help="a session to show or move (repeatable; default: the current session)",
    )
    p.add_argument("--note", help="one line: why the session moves")
    p.add_argument("--by-user", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_project)

    p = sub.add_parser("adopt", help="move sessions under the current session")
    p.add_argument("sessions", nargs="+", metavar="SID")
    p.add_argument("--note", help="one line: why the sessions move")
    p.add_argument("--by-user", action="store_true")
    p.set_defaults(func=cmd_adopt)

    p = sub.add_parser("root", help="show or set the root session of the account")
    p.add_argument("session", nargs="?", metavar="SID")
    p.add_argument("--by-user", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_root)

    p = sub.add_parser("grant", help="let another host read a session")
    p.add_argument("session")
    p.add_argument("--to", required=True, metavar="HOST")
    p.set_defaults(func=cmd_grant)

    p = sub.add_parser(
        "teleport", help="send a session: surrender this host's lease (send side)"
    )
    p.add_argument("session")
    p.add_argument("--to", metavar="HOST", help="reserve the lease for this host")
    p.set_defaults(func=cmd_teleport)

    p = sub.add_parser(
        "restore", help="receive a session into the current directory (receive side)"
    )
    p.add_argument("session", nargs="?")
    p.add_argument("--cwd", help="the workspace (default: the current directory)")
    p.add_argument(
        "--resume",
        action="store_true",
        help="then resume the session with the resume command of its harness",
    )
    p.add_argument(
        "--held",
        action="store_true",
        help="restore every session whose lease this host holds and that has no "
        "local copy (for a runner after a restart)",
    )
    p.add_argument(
        "--steal", action="store_true", help="take a lease that a gone host holds"
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="move other local copies aside; restore a session with no conversation",
    )
    p.add_argument("--no-tool-results", action="store_true")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("fork", help="continue a branch of a session under a new id")
    p.add_argument("session")
    p.add_argument("--branch", metavar="GENERATION")
    p.add_argument("--cwd", help="the workspace (default: the current directory)")
    p.add_argument("--resume", action="store_true", help="then resume the fork")
    p.set_defaults(func=cmd_fork)

    p = sub.add_parser(
        "launcher",
        help="send this host's heartbeat and close done background jobs",
    )
    p.add_argument(
        "--stay",
        action="store_true",
        help="do not stop when no session runs, act on launches, and stop idle "
        "sessions that wait for a message (for a service manager)",
    )
    p.add_argument(
        "--resume-held",
        action="store_true",
        help="restore the sessions whose lease the host holds, and resume those "
        "that need a process; run it in the host's workspace",
    )
    p.add_argument(
        "--runner",
        action="store_true",
        help="deprecated: the same as --stay --resume-held",
    )
    p.add_argument(
        "--harness",
        action="append",
        choices=registry.names(),
        help="run only the driver of this harness (repeatable; default: all "
        f"with --stay, else {registry.DEFAULT})",
    )
    p.add_argument(
        "--if-absent",
        action="store_true",
        help="exit 0 with no message if a launcher already runs (for hooks)",
    )
    p.add_argument(
        "--close-job",
        metavar="JOB",
        help="wait for the job's session to stop, then close the job if its "
        "session is done (for the SessionEnd hook)",
    )
    p.add_argument(
        "--unlock",
        action="store_true",
        help="with --quiet: the token can come from the keyring, which can ask "
        "for a passphrase (session start)",
    )
    p.set_defaults(func=cmd_launcher)

    p = sub.add_parser("harness", help="the harness plugins")
    harness_sub = p.add_subparsers(dest="harness_command", required=True)
    q = harness_sub.add_parser(
        "install",
        help="install or update the Hyperspace plugin of a harness for this "
        "client version",
    )
    q.add_argument("name", choices=registry.names(), help="the harness")
    q.set_defaults(func=cmd_harness_install)
    # `<harness>-plugin install`: an alias of `harness install` from before
    # the `harness` command (see "Compatibility" in the harness plugins spec).
    aliases = {f"{name}-plugin" for name in registry.names()}
    for name in registry.names():
        p = sub.add_parser(f"{name}-plugin")
        plugin_sub = p.add_subparsers(dest="plugin_command", required=True)
        q = plugin_sub.add_parser(
            "install", help="the same as `hyperspace harness install`"
        )
        q.set_defaults(func=cmd_harness_install, name=name)

    p = sub.add_parser(
        "hook", help="harness hooks: read the hook's JSON on stdin and act on it"
    )
    p.add_argument(
        "--notices",
        action="store_true",
        help="only print the session's pending notices for the agent",
    )
    p.add_argument(
        "--harness",
        choices=registry.names(),
        default=registry.DEFAULT,
        help=f"the harness that runs the hook (default: {registry.DEFAULT})",
    )
    p.set_defaults(func=cmd_hook)
    # The usage line shows no alias of `harness install`.
    shown = [n for n in sub.choices if n not in aliases]
    sub.metavar = "{" + ",".join(shown) + "}"
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # The footer must start even with no server configuration. It never
    # opens the state database, sets up logging or prompts for credentials.
    if args.command == "statusline":
        harness = registry.find(args.harness)
        if harness is None or harness.statusline is None:
            print(f"no status line for harness {args.harness!r}", file=sys.stderr)
            return 1
        harness.statusline(StatusLine(harness.name, args.note_width))
        return 0
    func: Callable[[argparse.Namespace, Config], int] = args.func
    # A hook must never fail the session, whatever the configuration, and the
    # harness shows what a hook writes to stderr.
    hook = args.command == "hook"
    quiet = args.quiet or hook
    # A service manager restarts a launcher with --stay. A non-zero exit and
    # the error on stderr show it why the launcher stopped.
    service = args.command == "launcher" and (args.stay or args.runner)
    try:
        cfg = config_mod.load()
        if not quiet:
            cfg.keyring_use = "interactive"
        elif getattr(args, "unlock", False):
            cfg.keyring_use = "once"
        _setup_logging(cfg, stderr=not hook)
        return func(args, cfg)
    except Exit as exc:
        if exc.message:
            print(f"hyperspace: {exc.message}", file=sys.stderr)
        return exc.code
    except (
        ConfigError,
        CredentialError,
        ApiError,
        httpx.HTTPError,
        OSError,
        MissingPart,
    ) as exc:
        message = _error_message(exc)
        if quiet:
            log.warning("%s: %s", type(exc).__name__, message)
            if not service and args.command != "request":
                return 0
        else:
            print(f"hyperspace: {message}", file=sys.stderr)
        return 2 if isinstance(exc, ConfigError) else 1


def _error_message(exc: Exception) -> str:
    """The text of an error for the user. The text of an httpx timeout does
    not say which wait ended."""
    if isinstance(exc, httpx.ConnectTimeout):
        return "no connection to the server in time"
    if isinstance(exc, httpx.TimeoutException):
        return TIMEOUT_MESSAGE
    return str(exc)


if __name__ == "__main__":
    raise SystemExit(main())
