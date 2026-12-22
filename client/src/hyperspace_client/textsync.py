"""Send the text of logs to the transcript search (see "Sync" and "Backfill"
in the transcript search spec). The `search` part of a harness plugin
extracts the passages; this module reads the bytes and sends them in
ranges that end at record boundaries."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from hyperspace_client.api import Api, ApiError, TextGap
from hyperspace_client.harness_api import LocalFile, LocalSession, Search
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Source
from hyperspace_protocol import CAP_SEARCH, MAX_PASSAGES, Passage

log = logging.getLogger("hyperspace")

# The most log bytes of one upload.
PART = 2 * 1024 * 1024
# The state key of the coverage end that this host sent for a generation.
STATE_KEY = "search_text:{}:{}:{}"
# A sequence of answers that move the start back and forth ends after this
# many uploads.
_MAX_GAPS = 8


@dataclass(frozen=True)
class Target:
    """One generation of a log, and how to read its bytes."""

    harness: str
    session_id: str
    generation: str
    # The bytes of the generation that the server has.
    length: int
    read: Callable[[int, int], bytes]
    # The end of the last complete record in some bytes (`commit_boundary`).
    boundary: Callable[[bytes], int]


def send(api: Api, search: Search, target: Target, start: int) -> int:
    """Send the passages of `target` from `start` (a record boundary) to its
    length. Return the coverage end on the server."""
    gaps = 0
    while start < target.length:
        data = target.read(start, min(target.length, start + PART))
        cut = target.boundary(data)
        if cut <= 0 and start + len(data) < target.length:
            # One record is larger than a part.
            data = target.read(start, target.length)
            cut = target.boundary(data)
        if cut <= 0:
            break
        passages = search.passages(data[:cut])
        if len(passages) > MAX_PASSAGES:
            # A passage starts at the start of its record.
            cut = passages[MAX_PASSAGES]["start"]
            passages = [p for p in passages if p["start"] < cut]
        moved: list[Passage] = [
            {**p, "start": p["start"] + start, "end": p["end"] + start}
            for p in passages
        ]
        try:
            coverage = api.put_text(
                target.harness,
                target.session_id,
                target.generation,
                {
                    "extractor": search.extractor,
                    "start": start,
                    "end": start + cut,
                    "passages": moved,
                },
            )
        except TextGap as exc:
            gaps += 1
            if gaps > _MAX_GAPS:
                raise
            start = exc.end
            continue
        start = coverage["end"]
    return start


def server_start(api: Api, search: Search, target: Target) -> int | None:
    """Where the text of `target` continues on the server: the coverage end,
    or the fork offset if there is no coverage or it is of another
    extractor. None if the server does not know the generation."""
    coverage = api.text_coverage(target.harness, target.session_id).get(
        target.generation
    )
    if coverage is None:
        return None
    if coverage["extractor"] == search.extractor:
        return coverage["end"]
    return coverage["fork_offset"]


def after_sync(ctx: Context, search: Search, session: LocalSession) -> None:
    """Send the text of the records that the sync sent, for each log of
    `session` that the search part indexes. The caller holds the sync lock.
    An error is logged; the next sync tries again."""
    try:
        if not ctx.api.has_capability(CAP_SEARCH):
            return
        record = ctx.state.session(session.harness, session.session_id)
        for f in ctx.adapter.files(session, dict(record.metadata)):
            if f.kind == "log" and search.indexed(f.rel_path):
                _send_file(ctx, search, session, f)
    except (ApiError, httpx.HTTPError, OSError) as exc:
        if isinstance(exc, ApiError) and exc.status == 429:
            # A sweep stops at the first refusal of the quota.
            raise
        log.warning("%s: text for search not sent: %s", session.session_id, exc)


def _send_file(
    ctx: Context, search: Search, session: LocalSession, f: LocalFile
) -> None:
    cursor = ctx.state.cursor(f.path, ctx.api.cache_identity)
    if cursor is None or not cursor.length:
        return
    key = STATE_KEY.format(session.harness, session.session_id, cursor.generation)
    sent = _sent(ctx.state, key, search.extractor)
    if sent is not None and sent >= cursor.length:
        return
    src = Source.of(ctx.adapter, f)
    target = Target(
        session.harness,
        session.session_id,
        cursor.generation,
        cursor.length,
        src.read,
        lambda data: ctx.adapter.commit_boundary(f.rel_path, data),
    )
    start = sent if sent is not None else server_start(ctx.api, search, target)
    if start is None:
        return
    end = send(ctx.api, search, target, start)
    ctx.state.put(key, f"{search.extractor} {end}")


def _sent(state: State, key: str, extractor: str) -> int | None:
    """The coverage end that this host sent with `extractor`, or None."""
    value = state.get(key)
    if value is None:
        return None
    name, _, end = value.rpartition(" ")
    if name != extractor or not end.isdigit():
        return None
    return int(end)
