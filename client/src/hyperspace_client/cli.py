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
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import EllipsisType
from typing import Any, cast

import httpx

from hyperspace_client import (
    agy_driver,
    agy_hooks,
    agy_install,
    attach,
    backfill,
    credentials,
    drivers,
    launch_common,
    launcher,
    projects,
    reach,
)
from hyperspace_client import config as config_mod
from hyperspace_client.adapters import LocalSession, Restorer
from hyperspace_client.adapters.agy import HARNESS as AGY
from hyperspace_client.adapters.agy import LOG as AGY_LOG
from hyperspace_client.adapters.agy import SESSION_ENV as AGY_SESSION_ENV
from hyperspace_client.adapters.agy import Agy
from hyperspace_client.adapters.claude_code import TRANSCRIPT, ClaudeCode
from hyperspace_client.api import MAX_PAGE, Api, ApiError, NotFound, ProjectConflict
from hyperspace_client.checkpoint import checkpoint
from hyperspace_client.children import link_children
from hyperspace_client.config import HARNESSES, Config, ConfigError
from hyperspace_client.credentials import CredentialError
from hyperspace_client.hooks import handle, notices
from hyperspace_client.notices import after_sync, refresh_states
from hyperspace_client.state import State
from hyperspace_client.status import (
    clean_note,
    drop_queue,
    end_continued,
    printable,
    queue,
    seq,
    write,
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
    CAP_LIVENESS,
    CAP_PROJECTS,
    CAP_SESSION_ORIGIN,
    CAP_SESSION_STATUS,
    ROOT,
    STATUSES,
    Launch,
    LaunchRequest,
    ProjectEvent,
    SessionStateBody,
    SessionSummary,
    StatusEvent,
    ValidationError,
    validate_project_request,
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
# Claude Code sets this in the environment of the session's tools and hooks.
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
# The longest wait for the sync lock of the current session.
STATUS_LOCK_WAIT = 10.0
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
# A full session id of Claude Code or agy, which `resolve_session` does not
# look up as a prefix.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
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


def _context(cfg: Config, state: State) -> Context:
    url, token = cfg.require_server()
    return Context(
        api=Api(url, token), state=state, adapter=ClaudeCode(), host=cfg.host
    )


def _agy_context(cfg: Config, ctx: Context) -> Context:
    """The context of the agy adapter, with the API and the state of
    `ctx`."""
    return Context(
        ctx.api,
        ctx.state,
        Agy(agy=cfg.agy_bin, state_dir=cfg.state_dir),
        ctx.host,
    )


def _agy_driver(cfg: Config, ctx: Context, **options: Any) -> agy_driver.AgyDriver:
    """The agy driver of this host, for a command that is not the
    launcher."""
    agy = cast(Agy, _agy_context(cfg, ctx).adapter)
    tmux = agy_driver.Tmux(
        agy_driver.tmux_config(config_mod.config_dir(), cfg.state_dir),
        os.environ.get(agy_driver.SOCKET_ENV) or agy_driver.SOCKET,
    )
    return agy_driver.AgyDriver(
        ctx,
        agy,
        tmux,
        cfg.heartbeat_interval,
        agy_args=cfg.launcher_agy_args,
        excluded=cfg.excludes,
        **options,
    )


def resolve_workspace(
    ctx: Context, session: LocalSession, cwd: str | None, event: str | None
) -> str:
    """The workspace of a session. See "Workspace" in the spec, and "The agy
    adapter" in the agy sessions spec."""
    record = ctx.state.session(session.harness, session.session_id)
    if isinstance(ctx.adapter, Agy):
        return ctx.adapter.sync_workspace(session.session_id, record.workspace)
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
        # For example, the id of a background job. Its transcript has no
        # conversation until Claude Code copies one into it. In an older job
        # shape, the conversation stays in the transcript of the session
        # that the job continues. The backup starts when the transcript gets
        # a conversation record.
        log.info("%s: no conversation; not backed up", session.session_id)
        return
    result = Syncer(ctx, session, workspace).run()
    # Each adapter of the client is a Restorer, so `after_sync` can move a
    # copy aside.
    after_sync(
        ctx,
        cast(Restorer, ctx.adapter),
        session,
        [b["host"] for b in result.session.get("branches", [])]
        if result.session is not None
        else None,
    )
    if isinstance(ctx.adapter, ClaudeCode):
        # The copy of a session in a background job can come after the sync
        # of the session's link to the job, or before it. Thus the syncs of
        # both check.
        end_continued(ctx, ctx.adapter, session.session_id)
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
        session = ctx.adapter.session_for_transcript(Path(args.transcript))
        if session is None:
            agy = _agy_context(cfg, ctx)
            session = agy.adapter.session_for_transcript(Path(args.transcript))
            if session is not None:
                ctx = agy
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
    if launch_common.off() or not isinstance(ctx.adapter, ClaudeCode):
        return
    try:
        if not ctx.api.has_capability(CAP_LIVENESS):
            return
        groups = ctx.adapter.live_processes(
            ctx.state.continued_from(ctx.adapter.harness)
        )
        if event == "SessionEnd":
            # The process can still be alive while its SessionEnd hook runs.
            # It is live for each id that it can write.
            groups = [ids for ids in groups if session_id not in ids]
        live = list(dict.fromkeys(sid for ids in groups for sid in ids))
        launcher.send_heartbeat(ctx, ctx.adapter, live, cfg.heartbeat_interval)
    except (ApiError, httpx.HTTPError) as exc:
        log.info("%s: no heartbeat: %s", session_id, exc)


def _sweep(cfg: Config, ctx: Context, if_stale: float | None) -> int:
    state = ctx.state
    if if_stale is not None:
        last = state.get("last_sweep")
        if last is not None and time.time() - float(last) < if_stale:
            return 0
    state.put("last_sweep", str(time.time()))
    if isinstance(ctx.adapter, ClaudeCode):
        # Before the syncs, so that the first sync of a new child session
        # sends its links.
        try:
            linked = link_children(ctx, ctx.adapter)
            log.info(
                "sweep: children: %d classified, %d linked, %d with no parent, %d sent",
                linked.classified,
                linked.linked,
                linked.unlinked,
                linked.sent,
            )
        except Exception as exc:  # noqa: BLE001
            # The links must not stop the backup.
            log.warning("sweep: children: %s: %s", type(exc).__name__, exc)
    count = _sweep_sessions(cfg, ctx)
    # agy has no hooks that sync a session, so a sweep also syncs agy sessions.
    agy = _agy_context(cfg, ctx)
    count += _sweep_sessions(cfg, agy)
    if isinstance(ctx.adapter, ClaudeCode):
        refresh_states(ctx, ctx.adapter)
    refresh_states(agy, cast(Agy, agy.adapter))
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


def cmd_agy_plugin(args: argparse.Namespace, cfg: Config) -> int:
    """Install or update the Hyperspace plugin of agy now, also if the
    setting `agy_plugin` is off or the user disabled the plugin."""
    client = launch_common.installed_version()
    if client is None:
        raise Exit(1, "the version of this client is not known")
    try:
        done = agy_install.ensure(cfg.agy_bin, cfg.state_dir, client, force=True)
    except OSError as exc:
        raise Exit(1, str(exc)) from None
    print(f"agy plugin: {done}")
    return 0


def cmd_hook(args: argparse.Namespace, cfg: Config) -> int:
    """The entry point for harness hooks: the hook's JSON is on stdin. A hook
    must never fail the session, so this always exits 0."""
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            body = cast(dict[str, Any], payload)
            if args.harness == AGY:
                text = agy_hooks.handle(body, cfg)
            elif args.notices:
                text = notices(body, cfg)
            else:
                text = handle(body, cfg)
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
    rows = [status_row(s, now, stalled_after) for s in sessions]
    rows.sort(key=lambda r: (r[0], r[1]))
    header = ["SESSION", "STATUS", "WHERE", "AGE", "TITLE", "NOTE"]
    _print_table([header] + [r[2] for r in rows])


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
        if args.all_pages:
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
        print(f"status    {_status_line(status)}")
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
    """The harness that runs this command: agy if only agy's session
    variable is set (G-6 in the agy sessions spec), else Claude Code."""
    if not os.environ.get(SESSION_ENV) and os.environ.get(AGY_SESSION_ENV):
        return AGY
    return ClaudeCode.harness


def _in_session() -> bool:
    return bool(os.environ.get(SESSION_ENV) or os.environ.get(AGY_SESSION_ENV))


def _current(state: State | None = None) -> str | None:
    """The session whose transcript the harness process of this command
    writes. `CLAUDE_CODE_SESSION_ID` can hold the own id of a background job
    (see `ClaudeCode.resolve`). `state` gives the sessions that continued in
    an id. None if no variable is set, or if the session of the job is not
    known. In agy, the session is the conversation."""
    sid = os.environ.get(SESSION_ENV)
    if not sid:
        agy = os.environ.get(AGY_SESSION_ENV)
        if not agy:
            return None
        try:
            return validate_session_id(agy)
        except ValidationError as exc:
            raise Exit(2, f"{AGY_SESSION_ENV}: {exc}") from None
    try:
        validate_session_id(sid)
    except ValidationError as exc:
        raise Exit(2, f"{SESSION_ENV}: {exc}") from None
    continued = state.continued_from(ClaudeCode.harness) if state else None
    return ClaudeCode().resolve(sid, continued)


def _current_for(cfg: Config) -> str | None:
    """The current session. Opens the client state to find the sessions that
    continued in the id."""
    if not os.environ.get(SESSION_ENV):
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
    if not os.environ.get(SESSION_ENV):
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
    if not session and os.environ.get(SESSION_ENV):
        raise Exit(
            2,
            "give a session id; the session of this background job is not known",
        )
    if not session:
        raise Exit(2, f"give a session id; {SESSION_ENV} is not set")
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
    Claude Code if the server has none, so that the request after this one
    gives the error."""
    if current is not None and sid == current:
        return current_harness()
    for harness in HARNESSES:
        try:
            api.manifest(harness, sid)
        except NotFound:
            continue
        return harness
    return ClaudeCode.harness


def set_status(
    ctx: Context,
    sid: str,
    request: dict[str, Any],
    harness: str = ClaudeCode.harness,
) -> StatusEvent | None:
    """Write an explicit status. For the current session, hold its sync lock,
    replace any queued write, and save the write as the declaration of the
    turn. The Stop hook then keeps this status. If a sync holds the lock for
    longer than a short wait, queue the write for that sync. Return the event,
    or None if the write was dropped or queued."""
    state = ctx.state
    if sid != _current(state) or harness != current_harness():
        base = seq(ctx.api.state(harness, sid).get("status"))
        # A session with a copy on this host keeps its saved status current,
        # so that its hooks base their writes on this event. A later sync
        # does not see the event as new, so the notice is added here.
        local = state.session(harness, sid)
        return write(
            ctx,
            harness,
            sid,
            request,
            base,
            local if local.transcript else None,
            notify=True,
        )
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


def _status_line(event: StatusEvent) -> str:
    source = event["source"]
    by = f"{source['kind']} on {source['host']}"
    if "session_id" in source:
        by += f" (session {source['session_id']})"
    note = event.get("note")
    note = f": {note}" if note else ""
    return printable(f"{_event_label(event)}{note} [{by}, {event['received'][:16]}]")


def _write_all(
    cfg: Config, sids: list[str], request: dict[str, Any], args: argparse.Namespace
) -> int:
    def run(ctx: Context, adapter: ClaudeCode) -> int:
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
        return 1 if failed else 0

    return _with_context(cfg, run)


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
        print(_status_line(event) if event else "no status")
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


# The log that `tail` reads, and how it counts and shows turns, by harness.
_TAILS: dict[str, tuple[str, Callable[[bytes], int], Callable[[bytes, int], str]]] = {
    ClaudeCode.harness: (TRANSCRIPT, ClaudeCode.prompts, ClaudeCode.format_tail),
    AGY: (AGY_LOG, Agy.prompts, Agy.format_tail),
}


def _read_range(
    api: Api,
    sid: str,
    generation: str,
    start: int,
    end: int,
    harness: str = ClaudeCode.harness,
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


def tail(api: Api, sid: str, turns: int, harness: str = ClaudeCode.harness) -> str:
    """The last `turns` turns of the active branch of a session's
    transcript. Read only the end of the transcript, in growing windows."""
    name, prompts, format_tail = _TAILS.get(harness, _TAILS[ClaudeCode.harness])
    manifest = api.manifest(harness, sid)
    entry = next(
        (f for f in manifest["files"] if f["path"] == name and f["kind"] == "log"),
        None,
    )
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
        if start == 0 or prompts(data) > turns:
            break
        window *= 4
    if start:
        data = data[data.find(b"\n") + 1 :]
    return format_tail(data, turns)


def cmd_tail(args: argparse.Namespace, cfg: Config) -> int:
    current = _current_for(cfg)
    url, token = cfg.require_server()
    with Api(url, token) as api:
        if args.session == ROOT:
            harness, sid = resolve_session(api, ROOT)
        else:
            sid = _target(args.session) if args.session else _target(None, current)
            harness = harness_of(api, sid, current)
        print(printable(tail(api, sid, args.n, harness)))
    return 0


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
        base = api.state(harness, sid).get("project", {}).get("seq", 0)
        body: dict[str, Any] = {
            "project": project,
            "source_kind": _source(by_user),
            "base_seq": base,
        }
        cleaned = clean_note(note)
        if cleaned is not None:
            body["note"] = cleaned
        if current and current != sid:
            body["source_session"] = current
        try:
            request = validate_project_request(body)
        except ValidationError as exc:
            raise Exit(2, str(exc)) from None
        try:
            api.add_project(harness, sid, request)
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
    adapter = cast(ClaudeCode, ctx.adapter)
    cwd = str(Path.cwd().resolve())
    stalled_after = STALLED_AFTER * 60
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
        # Only the list shows the recently done sessions. A session argument
        # names an open session.
        recent_done = 0 if args.new or args.session else cfg.attach_recent_done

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
            if not recent_done:
                return found
            done_filters = {k: v for k, v in filters.items() if k != "open"}
            done = ctx.api.sessions(
                **done_filters, status="done", limit=str(recent_done)
            )
            # A session that became `done` between the two reads, or the
            # root row, shows once.
            seen = {s["session_id"] for s in found}
            return found + [s for s in done if s["session_id"] not in seen]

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

        agy = (
            _agy_driver(cfg, ctx, workspace=cwd)
            if agy_driver.unavailable(cfg.agy_bin) is None
            else None
        )
        source = attach.Source(
            state,
            adapter,
            cfg.host,
            attach.SAVED_LIST.format(
                ctx.api.cache_identity, json.dumps(filters, sort_keys=True)
            ),
            sessions,
            hosts,
            remotes_of,
            agy,
        )
        load = source.load

        def cells(s: SessionSummary) -> attach.Cells:
            return status_row(s, time.time(), stalled_after)

        actions = attach.Actions(
            ctx,
            adapter,
            launcher.Launcher(
                ctx,
                adapter,
                cfg.claude_bin,
                cfg.heartbeat_interval,
                None,
                launches=cfg.launches,
                claude_args=cfg.launcher_claude_args,
                max_sessions=_local_limit(cfg, adapter.config_dir)[0],
                workspace=cwd,
                run_claude=attach.run_bg_trusting,
            ),
            cfg.claude_bin,
            cwd,
            no_remote=args.no_remote,
            kube_context=cfg.attach_kube_context,
            remotes=remotes,
            agy=agy,
            harnesses=new_harnesses(cfg),
        )
        actions.launcher.drop_empty_jobs()
        if agy is not None:
            agy.settle(launch_common.EMPTY_JOB_AGE)
        if args.new:
            if not attach.on_terminal():
                raise Exit(2, "--new needs a terminal")
            # A workspace with no host is a workspace on this host.
            host = args.host or (cfg.host if args.workspace else None)
            project = args.project
            if project is not None and project != ROOT:
                require_projects(ctx.api)
                project = resolve_session(ctx.api, project)[1]
            message, _ = actions.new(load, host, args.workspace, args.harness, project)
            if message:
                raise Exit(1, message)
            return 0
        if args.session == ROOT:
            args.session = resolve_session(ctx.api, ROOT)[1]
        if args.session:
            found = [r for r in load() if r.session_id.startswith(args.session)]
            if not found:
                raise Exit(1, f"no open session matches {args.session}")
            if len(found) > 1:
                raise Exit(2, f"more than one open session matches {args.session}")
            message = actions.message(found[0]) or actions.do(found[0])
            if message:
                raise Exit(1, message)
            return 0
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            _print_status_table(open_sessions(), stalled_after)
            raise Exit(2, "the list needs a terminal")

        def last_turns(sid: str) -> str:
            try:
                return printable(tail(ctx.api, sid, 3, harness_of(ctx.api, sid)))
            except Exit as exc:
                return exc.message

        return attach.Picker(
            load, actions, cells, last_turns, tree_mode=tree_mode, saved=source.saved
        ).run()
    finally:
        ctx.api.close()
        state.close()


def cmd_backfill_status(args: argparse.Namespace, cfg: Config) -> int:
    try:
        since = backfill.parse_age(args.since)
    except ValueError as exc:
        raise Exit(2, str(exc)) from None
    if args.rate <= 0:
        raise Exit(2, "--rate must be more than 0")

    def run(ctx: Context, adapter: ClaudeCode) -> int:
        ctx.api.require_capability(CAP_SESSION_STATUS)
        now = time.time()
        selection = backfill.select(
            ctx,
            adapter,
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
            adapter,
            selection.candidates,
            claude=cfg.claude_bin,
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
        api.grant(ClaudeCode.harness, args.session, args.to)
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


def _launch_prompt(args: argparse.Namespace) -> str:
    """The first message of a launch: the positional argument, or stdin
    with `--stdin`."""
    if args.stdin:
        if args.prompt is not None:
            raise Exit(1, "give a prompt or --stdin, not both")
        prompt = sys.stdin.read().rstrip("\r\n")
        if not prompt.strip():
            raise Exit(1, "a prompt is required")
        return prompt
    if args.prompt is None:
        raise Exit(1, "a prompt is required")
    return str(args.prompt)


def cmd_launch(args: argparse.Namespace, cfg: Config) -> int:
    state = State(cfg.state_dir)
    ctx = _context(cfg, state)
    # A follow-up runs in the harness of its caller (see "Follow-ups from an
    # agy session" in the agy plugin spec).
    harness: str = args.harness or current_harness()
    args.harness = harness
    try:
        if (
            not args.show
            and not args.cancel
            and (args.host or cfg.host) == cfg.host
            and "launch" not in ctx.api.whoami().get("scopes", [])
        ):
            return _direct_launch(args, cfg, ctx)
        ctx.api.require_capability(CAP_LAUNCH)
        if args.show and args.cancel:
            raise Exit(1, "--show cannot have --cancel")
        if args.show:
            if args.prompt is not None or args.stdin:
                raise Exit(1, "--show cannot have a prompt")
            shown = ctx.api.get_launch(harness, args.show)
            _print_launch(shown, args.json)
            return 0
        if args.cancel:
            if args.prompt is not None or args.stdin:
                raise Exit(1, "--cancel cannot have a prompt")
            item = ctx.api.cancel_launch(harness, args.cancel)
        else:
            prompt = _launch_prompt(args)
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
                adapter = cast(ClaudeCode, ctx.adapter)
                config_dir = (
                    Agy(agy=cfg.agy_bin).config_dir
                    if harness == AGY
                    else adapter.config_dir
                )
                limit, source = _local_limit(cfg, config_dir)
                capped = False
                try:
                    if harness == AGY:
                        capped = _agy_driver(
                            cfg,
                            ctx,
                            max_sessions=limit,
                            workspace=str(Path.cwd().resolve()),
                        ).launch_pending(lid)
                    else:
                        capped = launcher.Launcher(
                            ctx,
                            adapter,
                            cfg.claude_bin,
                            cfg.heartbeat_interval,
                            None,
                            claude_args=cfg.launcher_claude_args,
                            max_sessions=limit,
                            workspace=str(Path.cwd().resolve()),
                        ).launch_pending(lid)
                except Exception as exc:  # noqa: BLE001
                    log.error("launch %s: local pass: %s", lid, exc)
                try:
                    ctx.api.cancel_launch(harness, lid)
                except ApiError as exc:
                    if exc.status != 409:
                        raise
                else:
                    noun = "agy" if harness == AGY else "Claude Code"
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


def _direct_launch(args: argparse.Namespace, cfg: Config, ctx: Context) -> int:
    """Start the session in this process, with no launch record. See the
    direct launch spec."""
    prompt = _launch_prompt(args)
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
    adapter = cast(ClaudeCode, ctx.adapter)
    cwd = str(Path.cwd().resolve())
    if args.harness == AGY:
        missing = agy_driver.unavailable(cfg.agy_bin)
        if missing is not None:
            raise Exit(1, f"this host cannot run agy sessions: {missing}")
        driver = _agy_driver(cfg, ctx, launches=cfg.launches, workspace=cwd)
        driver.max_sessions = _local_limit(cfg, driver.config_dir)[0]
        result = driver.launch_direct(item)
    else:
        result = launcher.Launcher(
            ctx,
            adapter,
            cfg.claude_bin,
            cfg.heartbeat_interval,
            None,
            launches=cfg.launches,
            claude_args=cfg.launcher_claude_args,
            max_sessions=_local_limit(cfg, adapter.config_dir)[0],
            workspace=cwd,
        ).launch_direct(item)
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
    version = launch_common.installed_version()
    state = State(cfg.state_dir)
    adapter = ClaudeCode()
    try:
        if args.close_job:
            ctx = _context(cfg, state)
            try:
                launcher.close_after_exit(ctx, adapter, args.close_job, cfg.claude_bin)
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
        if names != [ClaudeCode.harness]:
            return _run_drivers(args, cfg, state, names, stay, version)
        with launch_common.host_lock(
            cfg.state_dir,
            cfg.host,
            adapter.config_dir,
            stays=stay,
            max_sessions=cfg.launcher_max_sessions,
        ) as lock:
            if lock is None:
                if not args.if_absent:
                    raise Exit(1, "a launcher already runs for this host")
                return 0
            ctx = _context(cfg, state)
            ctx.api.list_timeout = launch_common.LIST_TIMEOUT
            _warn_removed(cfg)

            def before_tick() -> None:
                _refresh_token(cfg, ctx)

            def takeover() -> bool:
                return launch_common.takeover_waits(
                    cfg.state_dir, cfg.host, adapter.config_dir
                )

            try:
                # A runner's main process must not stop when the server is
                # not available for a short time at its start.
                if not launch_common.connect(
                    ctx,
                    retry=stay,
                    advertised=reach.advertised(cfg.reach),
                    harnesses=new_harnesses(cfg),
                ):
                    log.warning("launcher: the server does not support liveness")
                    return 0
                code = launcher.Launcher(
                    ctx,
                    adapter,
                    cfg.claude_bin,
                    cfg.heartbeat_interval,
                    None if stay else cfg.launcher_idle_exit,
                    before_tick=before_tick,
                    takeover=None if stay else takeover,
                    resume_held=args.resume_held or args.runner,
                    stay=stay,
                    launches=cfg.launches,
                    claude_args=cfg.launcher_claude_args,
                    max_sessions=cfg.launcher_max_sessions,
                    idle_stop=cfg.idle_stop_minutes * 60.0,
                    workspace=str(Path.cwd().resolve()),
                    version=version,
                ).run()
            finally:
                ctx.api.close()
            if code == launch_common.RESTART:
                # The new process opens the state database again.
                state.close()
                launch_common.reexec(lock)
            return code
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
    the `harnesses` setting permits and whose program the host has (see the
    attach new harness spec)."""
    allowed = cfg.harnesses if cfg.harnesses is not None else list(HARNESSES)
    out: list[str] = []
    for h in HARNESSES:
        if h not in allowed:
            continue
        if h == ClaudeCode.harness and shutil.which(cfg.claude_bin) is None:
            continue
        if h == AGY and agy_driver.unavailable(cfg.agy_bin) is not None:
            continue
        out.append(h)
    return out


def _launcher_harnesses(args: argparse.Namespace, cfg: Config, stay: bool) -> list[str]:
    """The drivers of this launcher: those of `--harness`, else all with
    `--stay`, else Claude Code (the launcher of a Claude Code hook); only
    those that the `harnesses` setting permits."""
    wanted: list[str] = args.harness or (list(HARNESSES) if stay else ["claude-code"])
    allowed = cfg.harnesses if cfg.harnesses is not None else list(HARNESSES)
    return [h for h in HARNESSES if h in wanted and h in allowed]


def _run_drivers(
    args: argparse.Namespace,
    cfg: Config,
    state: State,
    names: list[str],
    stay: bool,
    version: str | None,
) -> int:
    """Run a launcher with the drivers of `names` (see "Harness drivers in
    the launcher" in the agy sessions spec)."""
    ctx = _context(cfg, state)
    ctx.api.list_timeout = launch_common.LIST_TIMEOUT
    _warn_removed(cfg)
    cwd = str(Path.cwd().resolve())
    resume_held = args.resume_held or args.runner
    claude = ClaudeCode()
    agy = cast(Agy, _agy_context(cfg, ctx).adapter)
    slots: list[drivers.Slot] = []
    if ClaudeCode.harness in names:

        def make_claude() -> drivers.Driver:
            return launcher.Launcher(
                ctx,
                claude,
                cfg.claude_bin,
                cfg.heartbeat_interval,
                None,
                resume_held=resume_held,
                stay=stay,
                launches=cfg.launches,
                claude_args=cfg.launcher_claude_args,
                max_sessions=cfg.launcher_max_sessions,
                idle_stop=cfg.idle_stop_minutes * 60.0,
                workspace=cwd,
            )

        slots.append(
            drivers.Slot(
                ClaudeCode.harness,
                claude.config_dir,
                lambda: (
                    None
                    if shutil.which(cfg.claude_bin)
                    else f"{cfg.claude_bin} not on the PATH"
                ),
                make_claude,
            )
        )
    if AGY in names:

        def make_agy() -> drivers.Driver:
            return _agy_driver(
                cfg,
                ctx,
                stay=stay,
                resume_held=resume_held,
                launches=cfg.launches,
                max_sessions=cfg.launcher_max_sessions,
                workspace=cwd,
                idle_stop=cfg.agy_idle_stop_minutes * 60.0,
                plugin_dir=cfg.state_dir if cfg.agy_plugin else None,
            )

        slots.append(
            drivers.Slot(
                AGY,
                agy.config_dir,
                lambda: agy_driver.unavailable(cfg.agy_bin),
                make_agy,
            )
        )
    group = drivers.Group(
        slots,
        cfg.state_dir,
        cfg.host,
        cfg.heartbeat_interval,
        None if stay else cfg.launcher_idle_exit,
        stays=stay,
        max_sessions=cfg.launcher_max_sessions,
        before_tick=lambda: _refresh_token(cfg, ctx),
        version=version,
    )
    try:
        if not launch_common.connect(
            ctx,
            retry=stay,
            advertised=reach.advertised(cfg.reach),
            harnesses=new_harnesses(cfg),
        ):
            log.warning("launcher: the server does not support liveness")
            return 0
        code = group.run()
        if code == 1:
            if not args.if_absent:
                raise Exit(
                    1,
                    "no driver started: a launcher already runs for this host, "
                    "or the host has no harness",
                )
            return 0
        if code == launch_common.RESTART:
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


def _with_context(cfg: Config, fn: Callable[[Context, ClaudeCode], int]) -> int:
    state = State(cfg.state_dir)
    ctx = _context(cfg, state)
    try:
        return fn(ctx, ClaudeCode())
    except TeleportError as exc:
        raise Exit(3, str(exc)) from None
    finally:
        ctx.api.close()
        state.close()


def cmd_teleport(args: argparse.Namespace, cfg: Config) -> int:
    def run(ctx: Context, adapter: ClaudeCode) -> int:
        agy = _agy_context(cfg, ctx)
        harness = harness_of(ctx.api, args.session)
        # If the server does not have the session, use the harness that has a
        # local copy of it.
        if harness == AGY or (
            not adapter.find_transcripts(args.session)
            and cast(Agy, agy.adapter).find_transcripts(args.session)
        ):
            ctx = agy
        print(send(ctx, cast(Restorer, ctx.adapter), args.session, args.to))
        return 0

    return _with_context(cfg, run)


def _exec_resume(argv: list[str], workspace: str) -> None:
    os.chdir(workspace)
    os.execvp(argv[0], argv)


def _restorer(cfg: Config, ctx: Context, harness: str) -> Restorer:
    if harness == AGY:
        return cast(Agy, _agy_context(cfg, ctx).adapter)
    return ClaudeCode()


def cmd_restore(args: argparse.Namespace, cfg: Config) -> int:
    workspace = str(Path(args.cwd or os.getcwd()).resolve())

    def run(ctx: Context, _: ClaudeCode) -> int:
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
    allowed = cfg.harnesses if cfg.harnesses is not None else list(HARNESSES)
    for harness in HARNESSES:
        if harness in allowed:
            _restore_held(ctx, _restorer(cfg, ctx, harness), workspace)
    return 0


def _restore_held(ctx: Context, adapter: Restorer, workspace: str) -> int:
    result = restore_held(ctx, adapter, workspace)
    print(f"restored {result.restored} {adapter.harness} sessions")
    return 0


def cmd_fork(args: argparse.Namespace, cfg: Config) -> int:
    workspace = str(Path(args.cwd or os.getcwd()).resolve())

    def run(ctx: Context, _: ClaudeCode) -> int:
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
        "--host", help="the host to start the session on (default: this host)"
    )
    p.add_argument(
        "--workspace",
        help="the absolute path of the session's directory on the host "
        "(default: the launcher's workspace)",
    )
    p.add_argument(
        "--harness",
        choices=HARNESSES,
        help="the program that runs the session (default: the harness of the "
        "current session, else claude-code)",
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
    p.set_defaults(func=cmd_launch)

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
    p.add_argument("--session", help=f"the session (default: ${SESSION_ENV})")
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
        help="list the open sessions, and connect the terminal to one in Claude Code",
    )
    p.add_argument("session", nargs="?", help="an open session, or a prefix of its id")
    p.add_argument("--all", action="store_true", help="also show child sessions")
    p.add_argument(
        "--no-remote",
        action="store_true",
        help="for a session of a different host, show the teleport steps; "
        "do not connect to that host",
    )
    p.add_argument(
        "--new", action="store_true", help="start a new session, then attach to it"
    )
    p.add_argument(
        "--host",
        help="with --new: the host of the session (default: this host with "
        "--workspace, else ask)",
    )
    p.add_argument(
        "--workspace",
        help="with --new: the absolute path of the session's directory on the "
        "host (default: ask)",
    )
    p.add_argument(
        "--harness",
        choices=HARNESSES,
        help="with --new: the harness of the session (default: ask if the host "
        "can start more than one)",
    )
    p.add_argument(
        "--project",
        metavar="PROJECT",
        help="with --new: the project of the session: a session id, a prefix, "
        "or root (default: root)",
    )
    p.set_defaults(func=cmd_attach)

    p = sub.add_parser("tail", help="print the last turns of a session")
    p.add_argument("session", nargs="?")
    p.add_argument("-n", type=int, default=3, help="the number of turns (default 3)")
    p.set_defaults(func=cmd_tail)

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
        help=f"a session to show or move (repeatable; default: ${SESSION_ENV})",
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
        help="then resume the session (claude --resume, or agy --conversation)",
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
        choices=HARNESSES,
        help="run only the driver of this harness (repeatable; default: all "
        "with --stay, else claude-code)",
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

    p = sub.add_parser("agy-plugin", help="the Hyperspace plugin of agy")
    agy_sub = p.add_subparsers(dest="agy_command", required=True)
    q = agy_sub.add_parser(
        "install", help="install or update the plugin for this client version"
    )
    q.set_defaults(func=cmd_agy_plugin)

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
        choices=HARNESSES,
        default=ClaudeCode.harness,
        help="the harness that runs the hook (default: claude-code)",
    )
    p.set_defaults(func=cmd_hook)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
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
    except (ConfigError, CredentialError, ApiError, httpx.HTTPError, OSError) as exc:
        message = _error_message(exc)
        if quiet:
            log.warning("%s: %s", type(exc).__name__, message)
            if not service:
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
