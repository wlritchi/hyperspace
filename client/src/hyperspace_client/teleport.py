"""Teleport: send a session from this host, and restore it on another.

See "Teleport" in the spec. `send` runs on the host that holds the lease:
it syncs the session, grants it to the target, moves the local copy aside,
and surrenders the lease. For an adapter that restores child sessions, it
does the same for each child session (see "Teleport (send)" in the
agy restore spec).

`restore` runs on the target, in the directory where the session must
continue: it takes the lease, writes the files with the server's bytes, and
records an arrival for the notice.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import httpx

from hyperspace_client.api import Api, ApiError, NotFound
from hyperspace_client.harness_api import (
    STUB_MAX,
    Fork,
    HarnessRestore,
    LivenessUnknown,
    LocalFile,
    LocalSession,
    Restorer,
    RestoreRefused,
    aside_path,
)
from hyperspace_client.notices import local_dependents
from hyperspace_client.state import Cursor, Segment, SessionRecord, State
from hyperspace_client.sync import (
    CHUNK,
    Context,
    Source,
    Syncer,
    with_session_metadata,
)
from hyperspace_protocol import (
    CAP_RESTORE_PRECONDITION,
    BlobManifest,
    GenerationInfo,
    LogManifest,
    Manifest,
    Placement,
    SessionStateBody,
    SessionSummary,
    TeleportResponse,
    validate_file_path,
    validate_metadata,
    validate_session_id,
)

log = logging.getLogger("hyperspace")


class TeleportError(Exception):
    """A teleport or restore that must stop. The message tells the user what
    to do."""


@dataclass
class RestoreResult:
    session_id: str
    workspace: str
    transcript: Path
    files: int = 0
    skipped: list[str] = field(default_factory=list[str])
    fast_forward: bool = False
    # The child sessions that the restore restored, and those that it could
    # not restore, with the reason.
    children: list[str] = field(default_factory=list[str])
    failed_children: list[str] = field(default_factory=list[str])


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hyperspace-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _is_running(adapter: Restorer, session_id: str) -> bool:
    """`adapter.is_running`. Raise `TeleportError` if the adapter cannot
    tell: the client does not change the files of a session that a process
    can have loaded."""
    try:
        return adapter.is_running(session_id)
    except LivenessUnknown as exc:
        raise TeleportError(
            f"{exc}. Hyperspace does not change the files of a session while "
            "it cannot tell if a process has it loaded."
        ) from None


def move_aside(transcript: Path, state: State) -> Path:
    """Rename a transcript so that the harness cannot resume it."""
    target = aside_path(transcript, time.time_ns())
    os.rename(transcript, target)
    state.forget_cursor(transcript)
    return target


def _log_bytes(api: Api, harness: str, sid: str, generation: str, length: int) -> bytes:
    parts: list[bytes] = []
    offset = 0
    while offset < length:
        end = min(offset + CHUNK, length)
        part = api.read_log(harness, sid, generation, offset, end)
        if len(part) != end - offset:
            raise TeleportError("incomplete log download")
        parts.append(part)
        offset = end
    return b"".join(parts)


def _active(entry: LogManifest) -> GenerationInfo:
    return next(g for g in entry["generations"] if g["id"] == entry["active"])


def _note_lease(record: SessionRecord, body: SessionStateBody, host: str) -> None:
    record.lease_state = body["lease"]["state"]
    record.lease_host = body["lease"].get("host")
    # A surrender ends this host's hold; a restore starts it.
    record.held_lease = record.lease_state == "held" and record.lease_host == host
    record.state = body["state"]
    record.state_updated = time.time()


# --- Send -----------------------------------------------------------------------


def send(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    to_host: str | None,
) -> str:
    """Surrender this host's lease, and those of the child sessions. Return
    a message for the user."""
    validate_session_id(session_id)
    with ExitStack() as stack:
        if not stack.enter_context(ctx.state.try_lock(adapter.harness, session_id)):
            raise TeleportError("another sync of this session is running")
        children = _send_children(ctx, adapter, session_id)
        for sid in children:
            if not stack.enter_context(ctx.state.try_lock(adapter.harness, sid)):
                raise TeleportError(f"another sync of child session {sid} is running")
        return _send(ctx, adapter, session_id, children, to_host)


def _send_children(ctx: Context, adapter: Restorer, session_id: str) -> list[str]:
    """The child sessions of a session and their children: those that the
    server has and those with a local copy."""
    if not adapter.restores_children:
        return []
    out: list[str] = []
    todo = [session_id]
    while todo:
        parent = todo.pop(0)
        found = [s["session_id"] for s in _children_of(ctx, adapter.harness, parent)]
        for sid in [*found, *adapter.local_children(parent)]:
            if sid != session_id and sid not in out:
                validate_session_id(sid)
                out.append(sid)
                todo.append(sid)
    return out


def _children_of(ctx: Context, harness: str, parent: str) -> list[SessionSummary]:
    """The child sessions of `parent` on the server. The check of the link
    also applies if the server ignores the `parent` filter."""
    return [
        s
        for s in ctx.api.all_sessions(harness=harness, parent=parent)
        if (s["metadata"].get("links") or {}).get("parent") == parent
    ]


def back_up(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    transcripts: list[Path],
    purpose: str,
) -> None:
    """Sync the session and check that the server has every local byte of
    it, including an incomplete last record. Raise `TeleportError` if not.
    The caller holds the session's sync lock."""
    harness = adapter.harness
    record = ctx.state.session(harness, session_id)
    if transcripts:
        adapter.prepare_send(session_id)
    for transcript in transcripts:
        session = adapter.session_for_transcript(transcript)
        assert session is not None
        workspace = adapter.backup_workspace(session, record.workspace)
        # The surrender needs the server copy to match the local file, also
        # when the file is now shorter with no new record.
        result = Syncer(ctx, session, workspace, empty_rewrites=True).run()
        if result.errors:
            raise TeleportError(f"cannot {purpose}: " + "; ".join(result.errors))
        metadata = ctx.state.session(harness, session_id).metadata
        for f in adapter.files(session, metadata):
            if not f.path.exists():
                continue
            data = Source.of(adapter, f).read(0)
            cursor = ctx.state.cursor(f.path, ctx.api.cache_identity)
            if f.kind == "log" or cursor is not None:
                if (cursor is None and data) or (
                    cursor is not None
                    and (
                        cursor.length != len(data)
                        or any(
                            hashlib.sha256(
                                data[s.offset : s.offset + s.length]
                            ).hexdigest()
                            != s.sha256
                            for s in cursor.segments
                        )
                    )
                ):
                    raise TeleportError(
                        f"cannot {purpose}: {f.rel_path} has unuploaded bytes"
                    )
            else:
                known = ctx.state.blob(
                    f.path, ctx.api.cache_identity, harness, session_id, f.rel_path
                )
                if known is None or known[2] != hashlib.sha256(data).hexdigest():
                    raise TeleportError(
                        f"cannot {purpose}: {f.rel_path} has unuploaded bytes"
                    )


def _send(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    children: list[str],
    to_host: str | None,
) -> str:
    harness = adapter.harness
    for sid in (session_id, *children):
        if _is_running(adapter, sid):
            what = "session" if sid == session_id else "child session"
            raise TeleportError(f"{what} {sid} is running on this host. Stop it first.")
    # Act only on the children whose lease this host holds, or that the
    # server does not have yet: their sync takes the lease.
    skipped: list[str] = []
    sends: list[str] = []
    for sid in children:
        try:
            lease = ctx.api.state(harness, sid)["lease"]
        except NotFound:
            sends.append(sid)
            continue
        if lease["state"] == "held" and lease.get("host") == ctx.host:
            sends.append(sid)
        else:
            holder = lease.get("host") or "no host"
            skipped.append(f"{sid} (lease {lease['state']}, {holder})")
    local = {sid: adapter.find_transcripts(sid) for sid in (session_id, *sends)}
    for sid in local:
        dependents = local_dependents(ctx, adapter, sid, skip=tuple(local))
        if dependents:
            raise TeleportError(
                f"{', '.join(dependents)} on this host read the files of {sid}, "
                "and cannot resume without them. Teleport them first."
            )
    for sid, transcripts in local.items():
        back_up(ctx, adapter, sid, transcripts, "surrender")
    if any(_is_running(adapter, sid) for sid in local):
        raise TeleportError("session started during sync; stop it before surrender")
    moved = _surrender(ctx, adapter, session_id, local[session_id], to_host)
    done: list[str] = []
    failed: list[str] = []
    for sid in sends:
        try:
            _surrender(ctx, adapter, sid, local[sid], to_host)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            log.warning("%s: child %s not surrendered: %s", session_id, sid, exc)
            failed.append(f"{sid}: {exc}")
        else:
            done.append(sid)
    where = f"on {to_host}" if to_host else "on the target host"
    lines = [f"Surrendered the lease of {session_id}."]
    if moved:
        lines.append(f"Moved the local transcript aside: {moved[0]}")
    if done:
        lines.append("Surrendered the child sessions: " + ", ".join(done))
    if skipped:
        lines.append("Skipped the child sessions: " + ", ".join(skipped))
    if failed:
        lines.append(
            "Could not surrender the child sessions (teleport each alone): "
            + "; ".join(failed)
        )
    lines.append(
        f"Next, {where}, in the directory where the session must continue:\n"
        f"  hyperspace restore {session_id} --resume"
    )
    return "\n".join(lines)


def _surrender(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    transcripts: list[Path],
    to_host: str | None,
) -> list[Path]:
    """Grant the session to the target, move its local copies aside, and
    surrender the lease. If the surrender fails, put the copies back. Return
    the paths that the copies have now."""
    harness = adapter.harness
    if to_host is not None and to_host != ctx.host:
        ctx.api.grant(harness, session_id, to_host)
    moved: list[tuple[Path, Path]] = []
    try:
        for transcript in transcripts:
            moved += adapter.move_aside(transcript, ctx.state)
        state = ctx.api.surrender(harness, session_id, to_host)
    except BaseException:
        for old, new in reversed(moved):
            os.replace(new, old)
        raise
    record = ctx.state.session(harness, session_id)
    _note_lease(record, state, ctx.host)
    ctx.state.save_session(record)
    return [new for _, new in moved]


# --- Receive ----------------------------------------------------------------------


class _UnconfirmedRestore(TeleportError):
    """The request may have committed. Do not remove its local files."""


def _confirm_teleport(
    api: Api,
    harness: str,
    sid: str,
    workspace: str,
    steal: bool,
    revision: str,
    teleport_id: str,
    already_sent: bool = False,
) -> TeleportResponse:
    uncertain = already_sent
    for attempt in range(2):
        try:
            response = api.teleport(
                harness, sid, workspace, steal, revision, teleport_id
            )
            if response["session"]["state"] == "conflicted":
                raise _UnconfirmedRestore(
                    f"restore committed, but the session is conflicted; `hyperspace show {sid}` "
                    "lists the branches. An admin can check for a false conflict. "
                    "A fork uses a NEW id, which other systems that use the session id "
                    "do not follow; do not fork unless the user asks."
                )
            return response
        except (httpx.HTTPError, ApiError) as exc:
            committed = isinstance(exc, ApiError) and exc.code.startswith(
                "teleport_committed_"
            )
            ambiguous = isinstance(exc, httpx.HTTPError) or (
                isinstance(exc, ApiError) and (exc.status >= 500 or exc.status == 408)
            )
            if committed:
                assert isinstance(exc, ApiError)
                raise _UnconfirmedRestore(
                    f"restore committed but cannot resume: {exc.detail}; "
                    f"inspect it with `hyperspace show {sid}`; ask an admin for help"
                ) from exc
            # These server-side transaction rejections establish that this
            # id did not commit. Authentication/rate-limit failures do not.
            definite = (
                isinstance(exc, ApiError)
                and exc.status in (400, 409)
                and exc.code
                in {
                    "stale_snapshot",
                    "lease_held",
                    "conflicted",
                    "bad_request",
                }
            )
            if definite or (not uncertain and not ambiguous):
                raise
            uncertain = True
            if attempt:
                raise _UnconfirmedRestore(
                    "restore files are complete, but lease confirmation is unavailable; retry restore before resume"
                ) from exc
    raise AssertionError("unreachable")


def _check_lease(manifest: Manifest, host: str, steal: bool) -> None:
    state = manifest["state"]
    if state["state"] == "conflicted":
        branches = ", ".join(
            f"{b['generation']} ({b['host']}, {b['activity']} activity)"
            for b in state.get("branches", [])
        )
        raise TeleportError(
            "the session is conflicted: two or more branches have activity; "
            "restore or teleport is refused. "
            "An admin can check for a false conflict. "
            f"`hyperspace fork {manifest['session_id']} --branch <generation>` "
            "continues one branch under a NEW id, which other systems that use the "
            "session id do not follow; do not fork unless the user asks. "
            f"Branches: {branches}"
        )
    lease = state["lease"]
    holder = lease.get("host")
    if lease["state"] == "free" or holder == host or steal:
        return
    raise TeleportError(
        f"{holder} {'holds' if lease['state'] == 'held' else 'has a reservation for'} "
        f"the lease. Run `hyperspace teleport {manifest['session_id']} --to {host}` "
        f"on {holder}, or use --steal if {holder} is gone."
    )


def _source_tool_results(api: Api, adapter: Restorer, manifest: Manifest) -> str | None:
    """The tool-results directory of the session at its last placement."""
    if not manifest["placements"]:
        return None
    source = manifest["placements"][-1]
    try:
        hosts = {h["name"]: h for h in api.hosts()}
    except (ApiError, httpx.HTTPError):
        return None
    config_dirs = hosts.get(source["host"], {}).get("config_dirs") or []
    if not config_dirs:
        return None
    return adapter.source_tool_results(
        config_dirs[0], source["workspace"], manifest["session_id"]
    )


def restore(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    workspace: str,
    steal: bool = False,
    force: bool = False,
    tool_results: bool = True,
    held_only: bool = False,
    _seen: frozenset[str] = frozenset(),
) -> RestoreResult:
    """Restore a session. First restore each session that it depends on
    (`Adapter.depends_on`) and that has no local copy, in the same workspace.
    `--steal` and `--force` apply only to `session_id`."""
    validate_session_id(session_id)
    seen = _seen | {session_id}
    with ctx.state.try_lock(adapter.harness, session_id) as locked:
        if not locked:
            raise TeleportError("another sync or restore of this session is running")
        result = _restore(
            ctx,
            adapter,
            session_id,
            workspace,
            steal,
            force,
            tool_results,
            held_only,
            lambda metadata: _restore_dependencies(
                ctx, adapter, session_id, metadata, workspace, tool_results, seen
            ),
        )
    if adapter.restores_children:
        _restore_children(
            ctx, adapter, result, steal, force, tool_results, held_only, {session_id}
        )
    return result


def _restore_dependencies(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    metadata: dict[str, Any],
    workspace: str,
    tool_results: bool,
    seen: frozenset[str],
) -> None:
    """Restore the sessions that `session_id` depends on and that have no
    local copy. Raise `TeleportError` if one fails: the harness cannot resume
    the session without it."""
    for sid in adapter.depends_on(metadata):
        if sid in seen:
            continue
        try:
            validate_session_id(sid)
        except ValueError:
            raise TeleportError(f"{session_id} depends on a bad session id") from None
        pending = ctx.state.get(f"restore_pending:{adapter.harness}:{sid}")
        if adapter.find_transcripts(sid) and not pending:
            continue
        try:
            restore(ctx, adapter, sid, workspace, tool_results=tool_results, _seen=seen)
        except (TeleportError, ApiError) as exc:
            raise TeleportError(
                f"{session_id} reads the files of {sid}, which this host does "
                f"not have, and the restore of {sid} failed: {exc}"
            ) from None
        log.info("%s: restored %s, which it depends on", session_id, sid)


def _restore_children(
    ctx: Context,
    adapter: Restorer,
    result: RestoreResult,
    steal: bool,
    force: bool,
    tool_results: bool,
    held_only: bool,
    seen: set[str],
) -> None:
    """Restore the child sessions of `result.session_id` that have no local
    copy, in the same workspace, and their children (see "Subagents" in the
    agy restore spec). A child that fails does not stop the others."""
    harness = adapter.harness
    for summary in _children_of(ctx, harness, result.session_id):
        sid = summary["session_id"]
        if sid in seen:
            continue
        seen.add(sid)
        try:
            validate_session_id(sid)
            pending = ctx.state.get(f"restore_pending:{harness}:{sid}")
            if adapter.find_transcripts(sid) and not pending:
                continue
            with ctx.state.try_lock(harness, sid) as locked:
                if not locked:
                    raise TeleportError("another sync or restore of it is running")
                child = _restore(
                    ctx,
                    adapter,
                    sid,
                    result.workspace,
                    steal,
                    force,
                    tool_results,
                    held_only,
                )
        except (TeleportError, ApiError, ValueError) as exc:
            log.warning("%s: child %s not restored: %s", result.session_id, sid, exc)
            result.failed_children.append(f"{sid}: {exc}")
            continue
        result.children.append(sid)
        _restore_children(
            ctx, adapter, child, steal, force, tool_results, held_only, seen
        )
        result.children += child.children
        result.failed_children += child.failed_children


def _restore(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    workspace: str,
    steal: bool,
    force: bool,
    tool_results: bool,
    held_only: bool,
    dependencies: Callable[[dict[str, Any]], None] | None = None,
) -> RestoreResult:
    harness = adapter.harness
    api = ctx.api
    api.require_capability(CAP_RESTORE_PRECONDITION)
    if _is_running(adapter, session_id):
        raise TeleportError("session is running on this host; stop it before restore")
    # The id names local files, and can come from the server.
    validate_session_id(session_id)
    pending_key = f"restore_pending:{harness}:{session_id}"
    pending_text = ctx.state.get(pending_key)
    pending: dict[str, Any] = {}
    if pending_text and pending_text.startswith("{"):
        pending = json.loads(pending_text)
    replay = pending.get("phase") == "sent"
    if replay:
        # The server ties the teleport id to the target host and workspace,
        # not to the credential. Thus a new credential for the same host can
        # replay the request. An older record names the credential.
        same_server = (
            pending.get("server") == api.server_identity
            and pending.get("host") == ctx.host
        ) or pending.get("server") == api.cache_identity
        if not same_server or pending.get("workspace") != workspace:
            raise TeleportError(
                "retry the pending restore with its original server, host, and workspace"
            )
        manifest = cast(Manifest, pending["manifest"])
        steal = bool(pending["steal"])
        tool_results = bool(pending["tool_results"])
    else:
        manifest = api.manifest(harness, session_id)
    if held_only and not replay:
        lease = manifest["state"]["lease"]
        if lease["state"] != "held" or lease.get("host") != ctx.host:
            raise TeleportError("this host does not hold the lease")
    _check_lease(manifest, ctx.host, steal)
    if dependencies is not None:
        dependencies(dict(manifest.get("metadata", {})))

    main = adapter.main_log([f["path"] for f in manifest["files"]])
    if main is None:
        raise TeleportError("the session has no restorable transcript")
    try:
        target = adapter.restore_target(session_id, workspace, main)
    except RestoreRefused as exc:
        raise TeleportError(str(exc)) from None
    others = adapter.other_copies(
        session_id, target, [f["path"] for f in manifest["files"]]
    )
    if others and not force:
        raise TeleportError(
            "a copy of this session is in another project directory: "
            f"{others[0]}. A second copy would make the resume fail. "
            "Use --force to move it aside."
        )

    revision = manifest.get("revision")
    if revision is None:
        raise TeleportError("server did not provide a restore revision")
    result = RestoreResult(session_id, workspace, target)
    prepared: list[tuple[LogManifest | BlobManifest, Path, bytes]] = []
    originals: dict[Path, bytes | None] = {}
    for entry in manifest["files"]:
        try:
            validate_file_path(entry["path"])
        except ValueError:
            result.skipped.append(entry["path"])
            continue
        path = adapter.restore_path(target, entry["path"])
        if path is None or (not tool_results and adapter.is_tool_result(entry["path"])):
            result.skipped.append(entry["path"])
            continue
        local = path.read_bytes() if path.exists() else None
        if entry["kind"] == "log":
            active = _active(entry)
            data = _log_bytes(api, harness, session_id, active["id"], active["length"])
            if local is not None and not data.startswith(local) and not force:
                raise TeleportError(
                    f"local {entry['path']} differs from the backup; use --force to preserve it and restore"
                )
        else:
            latest = entry["versions"][-1]
            if (
                local is not None
                and hashlib.sha256(local).hexdigest() != latest["sha256"]
            ):
                result.skipped.append(entry["path"])
                continue
            data = api.read_blob(harness, session_id, entry["path"], latest["version"])
            if (
                len(data) != latest["size"]
                or hashlib.sha256(data).hexdigest() != latest["sha256"]
            ):
                raise TeleportError(f"invalid download for {entry['path']}")
        originals[path] = local
        prepared.append((entry, path, data))
    if target not in originals:
        raise TeleportError("the session has no restorable transcript")
    transcript = next(data for _, path, data in prepared if path == target)
    if adapter.is_stub_data(transcript) and not force and not replay:
        raise TeleportError(_stub_message(ctx, adapter, session_id, transcript, main))
    try:
        step: HarnessRestore | None = adapter.prepare_restore(
            session_id,
            workspace,
            {entry["path"]: data for entry, _, data in prepared},
            force,
        )
    except RestoreRefused as exc:
        raise TeleportError(str(exc)) from None

    # Download everything before touching local files. Keep rollback copies
    # until the conditional lease request succeeds. Cursors save afterward.
    changed: list[Path] = []
    moved: list[tuple[Path, Path]] = []
    teleport_id = str(pending["teleport_id"]) if replay else "t_" + uuid.uuid4().hex
    pending = {
        "server": api.server_identity,
        "host": ctx.host,
        "workspace": workspace,
        "steal": steal,
        "tool_results": tool_results,
        "teleport_id": teleport_id,
        "manifest": manifest,
        "phase": "sent" if replay else "prepared",
    }
    ctx.state.put(pending_key, json.dumps(pending))
    uncertain = replay
    try:
        if _is_running(adapter, session_id):
            raise TeleportError("session started during restore")
        for path, local in originals.items():
            if (path.read_bytes() if path.exists() else None) != local:
                raise TeleportError(f"{path} changed during restore")
        for other in others:
            try:
                moved += adapter.move_aside(other, ctx.state)
            except OSError as exc:
                raise TeleportError(f"cannot move {other} aside: {exc}") from None
        for entry, path, data in prepared:
            local = originals[path]
            # The move of a different copy can also move this file.
            if not path.exists():
                local = None
            if local is not None and data != local and not data.startswith(local):
                moved.append((path, move_aside(path, ctx.state)))
            changed.append(path)
            if path.exists() and entry["kind"] == "log":
                with open(path, "ab") as f:
                    f.write(data[len(local or b"") :])
                    f.flush()
                    os.fsync(f.fileno())
                if path == target:
                    result.fast_forward = True
            elif local != data or not path.exists():
                _atomic_write(path, data)
        if step is not None:
            step.commit()
        pending["phase"] = "sent"
        ctx.state.put(pending_key, json.dumps(pending))
        response = _confirm_teleport(
            api, harness, session_id, workspace, steal, revision, teleport_id, replay
        )
    except BaseException as exc:
        if isinstance(exc, _UnconfirmedRestore) or replay:
            uncertain = True
            changed.clear()
            moved.clear()
        elif step is not None:
            step.rollback()
            if replay and isinstance(exc, ApiError) and exc.code == "stale_snapshot":
                # This id did not commit. Keep files blocked, but a later
                # retry can download a fresh snapshot and allocate a new id.
                pending["phase"] = "prepared"
                ctx.state.put(pending_key, json.dumps(pending))
        moved_paths = {old for old, _ in moved}
        for path in reversed(changed):
            if path in moved_paths or originals[path] is None:
                path.unlink(missing_ok=True)
            else:
                with open(path, "r+b") as f:
                    f.truncate(len(originals[path] or b""))
        for old, backup in reversed(moved):
            os.replace(backup, old)
        if not uncertain:
            ctx.state.put(pending_key, "")
        raise
    for entry, path, data in prepared:
        if entry["kind"] == "log":
            _save_log_cursor(ctx, harness, session_id, entry, path, data)
        else:
            st = path.stat()
            ctx.state.save_blob(
                path,
                st.st_size,
                st.st_mtime_ns,
                entry["versions"][-1]["sha256"],
                api.cache_identity,
                harness,
                session_id,
                entry["path"],
            )
        result.files += 1
    if step is not None:
        step.done()

    record = ctx.state.session(harness, session_id)
    record.workspace = workspace
    record.transcript = str(target)
    _note_lease(record, response["session"], ctx.host)
    # Metadata for later syncs comes from the restored files, as in a sync.
    # It must be complete now: for example, `local_dependents` reads it.
    record.metadata = with_session_metadata(
        adapter,
        LocalSession(harness, session_id, target),
        adapter.update_metadata({}, main, target.read_bytes()),
    )
    server_links = manifest.get("metadata", {}).get("links", {})
    for key in ("parent", "origin", "launch"):
        if key in server_links:
            record.metadata.setdefault("links", {})[key] = server_links[key]
    if server_links.get("launch"):
        ctx.state.put(
            f"launch_linked:{harness}:{session_id}:{server_links['launch']}", "1"
        )
    record.sent_metadata = {}
    ctx.state.save_session(record)

    source: Placement | None = response["teleport"].get("source")
    arrival: dict[str, Any] = {
        "teleport_id": response["teleport"]["id"],
        "target_host": ctx.host,
        "target_workspace": workspace,
        "tool_results": tool_results,
        **adapter.arrival_paths(target),
    }
    if source is not None and (
        source["host"] != ctx.host or source["workspace"] != workspace
    ):
        arrival["source"] = source
        old = (
            _source_tool_results(api, adapter, manifest)
            if "target_tool_results" in arrival
            else None
        )
        if old is not None:
            arrival["source_tool_results"] = old
        ctx.state.add_arrival(harness, session_id, arrival)
    ctx.state.put(pending_key, "")
    try:
        adapter.after_restore(session_id, workspace)
    except OSError as exc:
        log.warning("%s: restored, but not prepared to resume: %s", session_id, exc)
    return result


def _save_log_cursor(
    ctx: Context,
    harness: str,
    sid: str,
    entry: LogManifest,
    path: Path,
    data: bytes,
) -> None:
    active = _active(entry)
    st = path.stat()
    ctx.state.save_cursor(
        Cursor(
            local_path=str(path),
            server=ctx.api.cache_identity,
            harness=harness,
            session_id=sid,
            rel_path=entry["path"],
            generation=active["id"],
            length=len(data),
            dev=st.st_dev,
            ino=st.st_ino,
            segments=[Segment(0, len(data), hashlib.sha256(data).hexdigest())]
            if data
            else [],
        )
    )


def _stub_message(
    ctx: Context, adapter: Restorer, sid: str, data: bytes, main: str
) -> str:
    """Why a restore of a stub stops, and the sessions that can hold its
    conversation: a session that continued in it, or one with its title."""
    title = adapter.update_metadata({}, main, data).get("title")
    lines = [
        (
            f"the backup of {sid} holds no conversation, only records that name "
            f"it. {adapter.stub_reason}"
        )
    ]
    # A failed list gives only the sessions of the pages before the failure.
    summaries: list[SessionSummary] = []
    try:
        summaries.extend(ctx.api.all_sessions(harness=adapter.harness))
    except (ApiError, httpx.HTTPError) as exc:
        log.info("%s: no full search for the conversation: %s", sid, exc)
    for summary in summaries:
        meta = summary["metadata"]
        if summary["session_id"] == sid:
            continue
        if meta.get("links", {}).get("continued_in") != sid and (
            not title or meta.get("title") != title
        ):
            continue
        where = summary.get("last_placement")
        place = f" on {where['host']}:{where['workspace']}" if where else ""
        lines.append(f"Possible session: {summary['session_id']}{place}")
    lines.append("Use --force to restore it anyway.")
    return "\n".join(lines)


# --- Fork ----------------------------------------------------------------------------


@dataclass
class ForkResult:
    old_id: str
    new_id: str
    generation: str
    transcript: Path


def fork(
    ctx: Context,
    adapter: Restorer,
    session_id: str,
    workspace: str,
    branch: str | None = None,
) -> ForkResult:
    """Continue a branch of a session under a new id. The server selects the
    id; the adapter writes the copy in the harness's fork format; the new
    session's first sync uploads it and takes its lease."""
    harness = adapter.harness
    manifest = ctx.api.manifest(harness, session_id)
    logs: dict[str, LogManifest] = {
        f["path"]: f for f in manifest["files"] if f["kind"] == "log"
    }
    main = adapter.main_log(list(logs))
    entry = logs.get(main) if main is not None else None
    if main is None or entry is None:
        raise TeleportError("the session has no transcript on the server")
    generations = {g["id"]: g for g in entry["generations"]}
    if branch is None:
        branches = manifest["state"].get("branches", [])
        if manifest["state"]["state"] == "conflicted" and len(branches) > 1:
            choices = ", ".join(f"{b['generation']} ({b['host']})" for b in branches)
            raise TeleportError(
                f"choose a branch with --branch: {choices}. "
                "A fork uses a NEW id, which other systems that use the session id "
                "do not follow; do not fork unless the user asks. "
                "An admin can check for a false conflict."
            )
        branch = entry["active"]
    if branch not in generations:
        raise TeleportError(f"no generation {branch} in the transcript")
    length = generations[branch]["length"]
    # The generation of each log that follows the branch, by path.
    chosen: dict[str, GenerationInfo] = {main: generations[branch]}
    for path in adapter.branch_logs:
        other = logs.get(path)
        if other is None:
            raise TeleportError(f"the session has no {path} on the server")
        chosen[path] = _same_branch(
            other, entry, branch, manifest["state"]["state"] == "conflicted"
        )
    if length <= STUB_MAX and adapter.is_stub_data(
        _log_bytes(ctx.api, harness, session_id, branch, length)
    ):
        raise TeleportError(
            f"{session_id} holds no conversation, only records that name it; "
            "there is nothing to fork"
        )
    event = ctx.api.fork(harness, session_id, branch, length)
    new_id = validate_session_id(event["session_id"])
    plan = Fork(session_id, new_id, main, tuple(f["path"] for f in manifest["files"]))
    # `ctx.adapter` can be the adapter of a different harness; the sync of
    # the fork needs the adapter of the fork's harness.
    ctx = replace(ctx, adapter=adapter)
    # Copy every remote file, not only files discoverable on this host.
    # Upload from a private staging directory so a shared local plan cannot
    # replace the source plan before its backup is complete.
    with tempfile.TemporaryDirectory(prefix="fork-", dir=ctx.state.directory) as temp:
        session = LocalSession(harness, new_id, Path(temp) / f"{new_id}.jsonl")
        syncer = Syncer(ctx, session, workspace)
        metadata: dict[str, Any] = {}
        for index, item in enumerate(manifest["files"]):
            validate_file_path(item["path"])
            try:
                new_path = validate_file_path(adapter.fork_path(item["path"], plan))
            except RestoreRefused as exc:
                raise TeleportError(str(exc)) from None
            if item["kind"] == "log":
                gen = chosen.get(item["path"]) or _active(item)
                data = _log_bytes(
                    ctx.api, harness, session_id, gen["id"], gen["length"]
                )
                try:
                    data = adapter.fork_log(item["path"], data, plan)
                except RestoreRefused as exc:
                    raise TeleportError(str(exc)) from None
            else:
                version = item["versions"][-1]
                data = ctx.api.read_blob(
                    harness, session_id, item["path"], version["version"]
                )
                if hashlib.sha256(data).hexdigest() != version["sha256"]:
                    raise TeleportError(f"invalid download for {item['path']}")
            path = Path(temp) / str(index)
            path.write_bytes(data)
            local = LocalFile(new_path, item["kind"], path)
            if item["kind"] == "log" or len(data) > CHUNK * 2:
                metadata = syncer.sync_log(local, metadata)
            else:
                syncer.sync_blob(local)
        source = manifest.get("metadata", {})
        metadata = {**adapter.fork_metadata(dict(source)), **metadata}
        # The fork continues the task of the source, so it has the same
        # origin. The transcript does not hold the origin.
        origin = source.get("links", {}).get("origin")
        if origin:
            metadata["links"] = {**(metadata.get("links") or {}), "origin": origin}
        ctx.api.add_metadata(
            harness,
            new_id,
            workspace,
            validate_metadata(adapter.server_metadata(metadata)),
        )
    restored = restore(ctx, adapter, new_id, workspace)
    return ForkResult(session_id, new_id, branch, restored.transcript)


def _same_branch(
    entry: LogManifest, main: LogManifest, branch: str, conflicted: bool
) -> GenerationInfo:
    """The generation of a second log on the same branch as generation
    `branch` of the main log. If the session is not conflicted and `branch`
    is active, it is the active generation. Else it is the generation to
    which the host that wrote `branch` appended last: in a conflict, each
    host appends to its own branch of each log, and the server selects the
    active generation of each log separately."""
    if branch == main["active"] and not conflicted:
        return _active(entry)
    host = next(_writer(g) for g in main["generations"] if g["id"] == branch)
    mine = [g for g in entry["generations"] if _writer(g) == host]
    if not mine:
        raise TeleportError(
            f"{entry['path']} has no branch from host {host}, which wrote {branch}"
        )
    return max(mine, key=lambda g: g["last_append"])


def _writer(gen: GenerationInfo) -> str:
    """The host of the last append to a generation. An older server gives
    only the host that created it."""
    return gen.get("last_host", gen["host"])


@dataclass
class HeldRestore:
    restored: int
    # The sessions whose restore failed.
    failed: list[str]


def restore_held(ctx: Context, adapter: Restorer, workspace: str) -> HeldRestore:
    """Restore each session whose lease this host holds and that has no
    local copy or has a pending restore, each in its own last workspace on
    this host."""
    result = HeldRestore(0, [])
    # A completed lease transfer can precede the destination's first append,
    # so placement-based host filtering would hide a pending restore. Thus
    # filter by the lease. A server without the `lease_host` filter gives
    # all sessions, so the loop also checks the lease.
    for summary in ctx.api.all_sessions(harness=adapter.harness, lease_host=ctx.host):
        lease = summary["state"]["lease"]
        sid = summary["session_id"]
        if lease["state"] != "held" or lease.get("host") != ctx.host:
            continue
        if adapter.find_transcripts(sid) and not ctx.state.get(
            f"restore_pending:{adapter.harness}:{sid}"
        ):
            continue
        target = lease.get("workspace") or workspace
        try:
            done = restore(ctx, adapter, sid, target, held_only=True)
            result.restored += 1 + len(done.children)
        except (TeleportError, ApiError) as exc:
            log.warning("%s: not restored: %s", sid, exc)
            result.failed.append(sid)
    return result
