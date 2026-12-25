# vim: filetype=python
"""The Hyperspace HTTP API (Starlette).

See "HTTP API (v1)" and "Security" in the spec. `create_app` builds the
application from a store, an accounts file, and settings, so that tests can
run it in-process.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, unquote

import zstandard
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from accounts import AccountSources, Principal, parse_token
from embedding import DEFAULT_EMBEDDER
from finder import Finder
from hyperspace_protocol import (
    API_PREFIX,
    CAPABILITIES,
    DEFAULT_PASSAGE_READ,
    HEADER_ACTIVITY,
    HEADER_BASE_LENGTH,
    HEADER_SHA256,
    HEADER_WORKSPACE,
    HEADER_WORKSPACE_UTF8,
    LIVENESS_STATES,
    MAX_BODY,
    MAX_HEARTBEAT_HARNESSES,
    MAX_PASSAGE_READ,
    MAX_REACH_ENTRIES,
    MAX_SEARCH_LIMIT,
    MAX_SEARCH_QUERY,
    SEARCH_MODES,
    STATUSES,
    Launch,
    LaunchList,
    ProjectResponse,
    SessionList,
    SessionSummary,
    StatusResponse,
    TextCoverageList,
    ValidationError,
    WakeResponse,
    decode_workspace,
    validate_file_path,
    validate_harness,
    validate_heartbeat,
    validate_host_name,
    validate_id,
    validate_launch_failure,
    validate_launch_request,
    validate_launch_session,
    validate_project_request,
    validate_project_target,
    validate_request_change,
    validate_root_request,
    validate_session_id,
    validate_sha256,
    validate_status_request,
    validate_text_upload,
    validate_wake_request,
    validate_workspace,
)
from metrics import UNMATCHED_ROUTE, Metrics
from search import BadRange, Owner, TextGap
from store import (
    READ_CACHE_BYTES,
    READ_CONNECTIONS,
    Conflict,
    ListPosition,
    SessionDone,
    SessionKey,
    StaleProject,
    StaleRoot,
    StaleStatus,
    Store,
    StoreError,
    Writer,
    track_waits,
)

log = logging.getLogger("hyperspace")

_JSON_LIMIT = 64 * 1024
# A heartbeat can list MAX_HEARTBEAT_SESSIONS sessions and as many unclosed
# sessions with a reason each.
_HEARTBEAT_JSON_LIMIT = 1024 * 1024
# A launch carries a prompt of up to MAX_LAUNCH_PROMPT bytes. JSON can escape
# each byte as six characters.
_LAUNCH_JSON_LIMIT = 512 * 1024

_STATUS = {
    "not_found": 404,
    "conflict": 409,
    "exists": 409,
    "lease_held": 409,
    "conflicted": 409,
    "not_holder": 409,
    "stale_snapshot": 409,
    "stale_request": 409,
    "request_closed": 409,
    "outstanding_requests": 409,
    "already_acknowledged": 409,
    "stale_status": 409,
    "stale_project": 409,
    "stale_root": 409,
    "cycle": 409,
    "root": 409,
    "teleport_committed_conflict": 409,
    "teleport_committed_moved": 409,
    "session_done": 409,
    "lease_free": 409,
    "launch_state": 409,
    "request_used": 409,
    "text_gap": 409,
    "bad_request": 400,
    "bad_range": 400,
    "bad_digest": 400,
    "wrong_kind": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "too_large": 413,
    "rate_limited": 429,
}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    # Read-only accounts files; see `AccountSources`. None: no directory.
    accounts_dir: Path | None = None
    listen_host: str = "127.0.0.1"
    port: int = 8139
    max_body: int = MAX_BODY
    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    requests_per_minute: int = 1200
    bytes_per_day: int = 4 * 1024**3
    failed_auth_per_minute: int = 30
    global_failed_auth_per_minute: int = 1000
    # Connections for reads that do not write, and the page cache of each.
    read_connections: int = READ_CONNECTIONS
    read_cache_bytes: int = READ_CACHE_BYTES
    # A request that takes longer is logged at INFO, the others at DEBUG.
    slow_request_seconds: float = 1.0
    # The time between two passes that record the claims of launches that
    # expired (see `Store.expire_launch_claims`).
    launch_sweep_seconds: float = 60.0
    # The port of the Prometheus metrics. None: the server does not serve
    # them.
    metrics_port: int | None = None
    metrics_host: str = "127.0.0.1"
    # The time between two reads of the index files (see `IndexWarmer`). 0:
    # no reads.
    index_warm_seconds: float = 30.0
    # The embedding provider of the semantic search (see `make_embedder`),
    # the directory where it downloads its model files, the threads of a
    # local model, and a directory of pinned model files that replaces the
    # download.
    embedder: str = DEFAULT_EMBEDDER
    model_dir: Path | None = None
    embed_threads: int = 2
    local_model_dir: Path | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env
        default_data = (
            Path(env.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            / "hyperspace"
        )
        proxies = tuple(
            ipaddress.ip_network(p.strip(), strict=False)
            for p in env.get("HYPERSPACE_TRUSTED_PROXIES", "").split(",")
            if p.strip()
        )
        data_dir = Path(env.get("HYPERSPACE_DATA_DIR") or default_data)
        return cls(
            data_dir=data_dir,
            accounts_dir=Path(
                env.get("HYPERSPACE_ACCOUNTS_DIR") or data_dir / "accounts.d"
            ),
            listen_host=env.get("HYPERSPACE_LISTEN_HOST", "127.0.0.1"),
            port=int(env.get("HYPERSPACE_PORT", "8139")),
            max_body=min(int(env.get("HYPERSPACE_MAX_BODY", str(MAX_BODY))), MAX_BODY),
            trusted_proxies=proxies,
            requests_per_minute=int(env.get("HYPERSPACE_RATE_PER_MINUTE", "1200")),
            bytes_per_day=int(env.get("HYPERSPACE_BYTES_PER_DAY", str(4 * 1024**3))),
            failed_auth_per_minute=int(
                env.get("HYPERSPACE_FAILED_AUTH_PER_MINUTE", "30")
            ),
            global_failed_auth_per_minute=int(
                env.get("HYPERSPACE_GLOBAL_FAILED_AUTH_PER_MINUTE", "1000")
            ),
            read_connections=int(
                env.get("HYPERSPACE_READ_CONNECTIONS", str(READ_CONNECTIONS))
            ),
            read_cache_bytes=int(
                env.get("HYPERSPACE_READ_CACHE_BYTES", str(READ_CACHE_BYTES))
            ),
            slow_request_seconds=float(env.get("HYPERSPACE_SLOW_REQUEST_SECONDS", "1")),
            metrics_port=int(env["HYPERSPACE_METRICS_PORT"])
            if env.get("HYPERSPACE_METRICS_PORT")
            else None,
            metrics_host=env.get("HYPERSPACE_METRICS_HOST", "127.0.0.1"),
            index_warm_seconds=float(env.get("HYPERSPACE_INDEX_WARM_SECONDS", "30")),
            embedder=env.get("HYPERSPACE_EMBEDDER") or DEFAULT_EMBEDDER,
            model_dir=Path(env.get("HYPERSPACE_MODEL_DIR") or data_dir / "models"),
            embed_threads=int(env.get("HYPERSPACE_EMBED_THREADS", "2")),
            local_model_dir=Path(env["HYPERSPACE_LOCAL_MODEL_DIR"])
            if env.get("HYPERSPACE_LOCAL_MODEL_DIR")
            else None,
        )


class ApiError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


@dataclass
class _Limiter:
    """In-memory limits. They reset when the server restarts.

    Failed authentications are counted for each client address (IPv6 by /64
    prefix). An address over the limit gets no further checks of its tokens,
    so it cannot keep guessing. A credential that authenticated from that
    address in the last day is still checked, so that the failures of other
    clients behind a shared address do not lock out known clients. Both tables
    have a fixed maximum size.
    """

    settings: Settings
    max_entries: int = 10_000
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _requests: dict[str, deque[float]] = field(default_factory=dict[str, deque[float]])
    _failures: OrderedDict[str, deque[float]] = field(
        default_factory=OrderedDict[str, deque[float]]
    )
    _known: OrderedDict[tuple[str, str], float] = field(
        default_factory=OrderedDict[tuple[str, str], float]
    )
    # Failed authentications from all addresses in the last minute. Its
    # length is at most the global limit.
    _global: deque[float] = field(default_factory=deque[float])
    _bytes: dict[tuple[str, str], int] = field(
        default_factory=dict[tuple[str, str], int]
    )

    @staticmethod
    def address_key(address: str) -> str:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return address
        if ip.version == 6:
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
        return str(ip)

    @staticmethod
    def _trim(window: deque[float], now: float) -> None:
        while window and window[0] <= now - 60:
            window.popleft()

    def request(self, credential: str) -> bool:
        with self._lock:
            now = time.monotonic()
            window = self._requests.setdefault(credential, deque())
            self._trim(window, now)
            if len(window) >= self.settings.requests_per_minute:
                return False
            window.append(now)
            return True

    def failed_auth(self, client: str) -> None:
        key = self.address_key(client)
        with self._lock:
            now = time.monotonic()
            window = self._failures.pop(key, None) or deque()
            self._trim(window, now)
            window.append(now)
            self._failures[key] = window
            if len(self._failures) > self.max_entries:
                self._evict(now)
            self._trim(self._global, now)
            if len(self._global) < self.settings.global_failed_auth_per_minute:
                self._global.append(now)

    def _evict(self, now: float) -> None:
        """Cut the failure table to 90% of its size, in one pass. Drop
        entries that are not blocked first, oldest first. The cut is larger
        than one entry, so the pass runs at most once for each tenth of the
        table. The global limit applies whatever this table holds."""
        target = self.max_entries * 9 // 10
        limit = self.settings.failed_auth_per_minute
        for key in list(self._failures):
            if len(self._failures) <= target:
                return
            window = self._failures[key]
            self._trim(window, now)
            if len(window) < limit:
                del self._failures[key]
        while len(self._failures) > target:
            self._failures.popitem(last=False)

    def succeeded(self, client: str, credential: str) -> None:
        key = (self.address_key(client), credential)
        with self._lock:
            self._known.pop(key, None)
            self._known[key] = time.monotonic()
            while len(self._known) > self.max_entries:
                self._known.popitem(last=False)

    def may_check(self, client: str, credential: str | None) -> bool:
        """False if the server must refuse this request without checking
        its token.

        Unknown credentials are refused from an address over its limit, and
        from all addresses while the global limit is reached. A credential
        that authenticated from this address in the last day is always
        checked.
        """
        key = self.address_key(client)
        now = time.monotonic()
        with self._lock:
            window = self._failures.get(key)
            if window is not None:
                self._trim(window, now)
                if not window:
                    del self._failures[key]
                    window = None
            self._trim(self._global, now)
            blocked = (
                window is not None
                and len(window) >= self.settings.failed_auth_per_minute
            ) or len(self._global) >= self.settings.global_failed_auth_per_minute
            if not blocked:
                return True
            if credential is None:
                return False
            seen = self._known.get((key, credential))
            return seen is not None and now - seen < 86_400

    def add_bytes(self, credential: str, count: int) -> bool:
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        with self._lock:
            key = (credential, day)
            total = self._bytes.get(key, 0) + count
            if total > self.settings.bytes_per_day:
                return False
            self._bytes = {k: v for k, v in self._bytes.items() if k[1] == day}
            self._bytes[key] = total
            return True


_warned_peers: set[str] = set()


def _harnesses_ok(names: list[object]) -> bool:
    """True if the harnesses of a host are a short list of valid harness
    names with no duplicates. The server does not check that it knows them."""
    if len(names) > MAX_HEARTBEAT_HARNESSES:
        return False
    if not all(isinstance(n, str) for n in names) or len(set(names)) < len(names):
        return False
    try:
        for name in names:
            validate_harness(cast(str, name))
    except ValidationError:
        return False
    return True


def _reach_ok(reach: list[object]) -> bool:
    """True if the ways to reach a host are within the limits: a few
    entries of short keys, with string and integer values."""
    if len(reach) > MAX_REACH_ENTRIES:
        return False
    for entry in reach:
        if not isinstance(entry, dict) or len(entry) > 16:  # pyright: ignore[reportUnknownArgumentType]
            return False
        for key, value in cast(dict[object, object], entry).items():
            if not isinstance(key, str) or len(key) > 64:
                return False
            if isinstance(value, bool) or not isinstance(value, str | int):
                return False
            if isinstance(value, str) and len(value) > 4096:
                return False
            if isinstance(value, int) and not -(2**31) <= value < 2**31:
                return False
    return True


def _is_trusted(
    address: str, trusted: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in net for net in trusted)


def _warn_untrusted_forwarding(peer: str) -> None:
    """Log once for each peer that sends X-Forwarded-For but is not a
    trusted proxy. Behind such a proxy, every client has the proxy's
    address, so the failed-auth limit applies to all clients together."""
    if peer in _warned_peers or len(_warned_peers) > 100:
        return
    _warned_peers.add(peer)
    log.warning(
        "%s sends X-Forwarded-For but is not in HYPERSPACE_TRUSTED_PROXIES; "
        "all clients behind it share one address for rate limits",
        peer,
    )


def client_address(
    request: Request,
    trusted: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> str:
    """The client address. `X-Forwarded-For` counts only through trusted
    proxies: the result is the rightmost address that is not trusted."""
    peer = request.client.host if request.client else "unknown"
    chain = [peer]
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        chain = [a.strip() for a in forwarded.split(",") if a.strip()] + [peer]
        if not _is_trusted(peer, trusted):
            _warn_untrusted_forwarding(peer)
    for address in reversed(chain):
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return address
        if not any(ip in net for net in trusted):
            return address
    return chain[0]


def blob_path(request: Request) -> str:
    """The session file path of a blob route, decoded once from the raw
    request path. Some ASGI layers decode `scope["path"]` more than once,
    which would turn an encoded `%20` in a file name into a space."""
    raw = request.scope.get("raw_path")
    if isinstance(raw, bytes):
        text = raw.decode("latin-1").split("?", 1)[0]
        marker = "/blobs/"
        index = text.find(marker)
        if index >= 0:
            return unquote(text[index + len(marker) :])
    return str(request.path_params["path"])


Handler = Callable[[Request, Principal], Awaitable[Response]]

# The version of the cursor format, and the longest cursor that the server
# accepts. A cursor that the server makes is much shorter.
_CURSOR_VERSION = 1
_MAX_CURSOR = 1024
_MAX_SORT_KEY = 64


def encode_cursor(position: ListPosition) -> str:
    """The opaque cursor of a position in the session list: URL-safe base64,
    with no padding, of a JSON array. It has only the sort key and the public
    key of the session, so it shows nothing that the page does not show."""
    raw = json.dumps(
        [_CURSOR_VERSION, position.sort_key, position.harness, position.session_id],
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def decode_cursor(cursor: str) -> ListPosition:
    """The position in a cursor from `encode_cursor`. Raise `ApiError` with
    `bad_request` if the cursor is not valid."""
    invalid = ApiError("bad_request", "invalid cursor")
    if len(cursor) > _MAX_CURSOR:
        raise invalid
    try:
        raw = base64.b64decode(
            cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
        )
        value = json.loads(raw)
    except (binascii.Error, ValueError):
        raise invalid from None
    if (
        not isinstance(value, list)
        or len(value) != 4  # type: ignore[arg-type]
        or type(value[0]) is not int
        or value[0] != _CURSOR_VERSION
        or not all(isinstance(v, str) for v in value[1:])  # type: ignore[index]
    ):
        raise invalid
    sort_key, harness, session_id = value[1:]  # type: ignore[misc]
    if not 0 < len(sort_key) <= _MAX_SORT_KEY:
        raise invalid
    try:
        validate_harness(harness)
        validate_session_id(session_id)
    except ValidationError:
        raise invalid from None
    return ListPosition(sort_key, harness, session_id)


# The methods of the routes, and HEAD. The metrics count other methods as
# "other", so that a client cannot add label values.
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE"})


_PARAM_NAME = re.compile(r"[a-z_]{1,32}")


def _param_names(scope: Scope) -> str:
    """The names of the query parameters, sorted, or `-` for none. A name
    that no API parameter could have is `?`, so that a client cannot put
    arbitrary text in the log."""
    query = scope.get("query_string", b"").decode("latin-1")
    names = sorted(
        {
            name if _PARAM_NAME.fullmatch(name) else "?"
            for name, _ in parse_qsl(query, keep_blank_values=True)
        }
    )
    return ",".join(names) if names else "-"


@dataclass
class _RequestRecord:
    """What the request log needs to know from inside the request."""

    host: str = "-"


_request: ContextVar[_RequestRecord | None] = ContextVar(
    "hyperspace_request", default=None
)


class _RequestLog:
    """Log each HTTP request with its duration and its waits for the store
    connections: at INFO if it took longer than `slow_seconds`, else at DEBUG.
    Also add the request to the metrics.

    The log has the method, the path, the names of the query parameters, the
    status, and the host of the credential. It has no query values, no
    headers, and no body, so it has no tokens and no transcript content.
    """

    def __init__(self, app: ASGIApp, slow_seconds: float, metrics: Metrics) -> None:
        self.app = app
        self.slow_seconds = slow_seconds
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.monotonic()
        status = 500
        record = _RequestRecord()

        async def send_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        token = _request.set(record)
        self.metrics.requests_in_progress.inc()
        with track_waits() as waits:
            try:
                await self.app(scope, receive, send_status)
            finally:
                _request.reset(token)
                elapsed = time.monotonic() - start
                self.metrics.requests_in_progress.dec()
                # The router puts the matched route in the scope.
                route = getattr(scope.get("route"), "path", UNMATCHED_ROUTE)
                method = scope["method"]
                if method not in _METHODS:
                    method = "other"
                self.metrics.observe_request(
                    method, route, status, elapsed, waits.writer, waits.reader
                )
                slow = elapsed > self.slow_seconds
                log.log(
                    logging.INFO if slow else logging.DEBUG,
                    "%s %s %r params=%s status=%d time=%.3fs writer_wait=%.3fs "
                    "reader_wait=%.3fs host=%s",
                    "slow request" if slow else "request",
                    scope["method"],
                    scope["path"],
                    _param_names(scope),
                    status,
                    elapsed,
                    waits.writer,
                    waits.reader,
                    record.host,
                )


def create_app(
    store: Store,
    accounts: AccountSources,
    settings: Settings,
    metrics: Metrics | None = None,
    finder: Finder | None = None,
) -> Starlette:
    limiter = _Limiter(settings)
    if metrics is None:
        metrics = Metrics()
    if finder is None:
        finder = Finder(store, store.search_index())

    def now() -> datetime:
        return datetime.now(UTC)

    def error(
        code: str, detail: str = "", body: dict[str, Any] | None = None
    ) -> JSONResponse:
        payload: dict[str, Any] = {"error": code}
        if detail:
            payload["detail"] = detail
        if body:
            payload.update(body)
        return JSONResponse(payload, status_code=_STATUS.get(code, 400))

    def authed(
        *scopes: str,
    ) -> Callable[[Handler], Callable[[Request], Awaitable[Response]]]:
        def wrap(handler: Handler) -> Callable[[Request], Awaitable[Response]]:
            async def endpoint(request: Request) -> Response:
                header = request.headers.get("authorization", "")
                token = header[7:].strip() if header.startswith("Bearer ") else ""
                parsed = parse_token(token)
                credential_id = parsed[0] if parsed is not None else None
                client = client_address(request, settings.trusted_proxies)
                if not limiter.may_check(client, credential_id):
                    return error("rate_limited", "too many failed authentications")
                principal = accounts.authenticate(token, now()) if token else None
                if principal is None:
                    limiter.failed_auth(client)
                    return error("unauthorized")
                limiter.succeeded(client, principal.credential)
                record = _request.get()
                if record is not None:
                    record.host = principal.host
                if not limiter.request(principal.credential):
                    return error("rate_limited", "too many requests")
                missing = [s for s in scopes if s not in principal.scopes]
                if missing:
                    return error("forbidden", f"missing scope: {', '.join(missing)}")
                # A wake credential has no other scope, but it must not get
                # the endpoints that need no scope either.
                if "wake" in principal.scopes and "wake" not in scopes:
                    return error("forbidden", "a wake credential can only send wakes")
                try:
                    return await handler(request, principal)
                except Conflict as exc:
                    # The authorized append captured this state before it
                    # released its transaction. Never look the session up
                    # again here: an admin may have purged and replaced it.
                    if exc.session is None:
                        return error("not_found", "session")
                    return error(
                        "conflict",
                        exc.detail,
                        {
                            "generation": exc.generation,
                            "length": exc.length,
                            "session": exc.session,
                        },
                    )
                except StaleStatus as exc:
                    body = {"status": exc.current} if exc.current is not None else None
                    return error(exc.code, exc.detail, body)
                except StaleProject as exc:
                    current = exc.current
                    body = {"project": current} if current is not None else None
                    return error(exc.code, exc.detail, body)
                except StaleRoot as exc:
                    return error(exc.code, exc.detail, dict(exc.current))
                except SessionDone as exc:
                    # A field, so that a sender can bounce the message without
                    # parsing the detail.
                    done: dict[str, Any] = {"verdict": "done"}
                    if exc.note:
                        done["note"] = exc.note
                    return error(exc.code, exc.detail, done)
                except StoreError as exc:
                    return error(exc.code, exc.detail)
                except ApiError as exc:
                    return error(exc.code, exc.detail)
                except ValidationError as exc:
                    return error("bad_request", str(exc))

            return endpoint

        return wrap

    def session_key(request: Request, principal: Principal) -> SessionKey:
        harness = validate_harness(request.path_params["harness"])
        sid = validate_session_id(request.path_params["sid"])
        return SessionKey(principal.account, harness, sid)

    def writer(request: Request, principal: Principal) -> Writer:
        encoded = request.headers.get(HEADER_WORKSPACE_UTF8)
        workspace = (
            decode_workspace(encoded)
            if encoded is not None
            else request.headers.get(HEADER_WORKSPACE)
        )
        if workspace is None:
            raise ApiError("bad_request", f"missing {HEADER_WORKSPACE} header")
        return Writer(principal.account, principal.host, validate_workspace(workspace))

    async def read_body(request: Request, limit: int) -> bytes:
        declared = request.headers.get("content-length")
        if declared is not None and int(declared) > limit:
            raise ApiError("too_large", f"body is larger than {limit} bytes")
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise ApiError("too_large", f"body is larger than {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    async def read_data(request: Request) -> bytes:
        """Read a file-data body, and decompress it if it is zstd."""
        raw = await read_body(request, settings.max_body)
        encoding = request.headers.get("content-encoding", "identity").lower()
        if encoding == "identity":
            return raw
        if encoding != "zstd":
            raise ApiError("bad_request", f"unsupported encoding {encoding}")
        try:
            reader = zstandard.ZstdDecompressor().stream_reader(raw)
            data = reader.read(settings.max_body + 1)
        except zstandard.ZstdError as exc:
            raise ApiError("bad_request", f"invalid zstd body: {exc}") from None
        if len(data) > settings.max_body:
            raise ApiError("too_large", "decompressed body is too large")
        return data

    async def read_json(request: Request, limit: int = _JSON_LIMIT) -> dict[str, Any]:
        raw = await read_body(request, limit)
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError("bad_request", f"invalid JSON: {exc}") from None
        if not isinstance(value, dict):
            raise ApiError("bad_request", "the body must be a JSON object")
        return value  # type: ignore[return-value]

    def int_param(request: Request, name: str, default: int | None) -> int | None:
        value = request.query_params.get(name)
        if value is None:
            return default
        try:
            result = int(value)
        except ValueError:
            raise ApiError("bad_request", f"{name} must be an integer") from None
        if result < 0:
            raise ApiError("bad_request", f"{name} must not be negative")
        return result

    def choices(
        values: list[str], allowed: tuple[str, ...], name: str
    ) -> set[str] | None:
        """A repeatable query parameter. Each value can also be a
        comma-separated list. `None` means no filter."""
        if not values:
            return None
        split = [part for value in values for part in value.split(",")]
        for value in split:
            if value not in allowed:
                raise ApiError("bad_request", f"{name} must be one of {list(allowed)}")
        return set(split)

    # --- Endpoints --------------------------------------------------------

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    @authed()
    async def whoami(request: Request, principal: Principal) -> Response:
        return JSONResponse(
            {
                "account": principal.account,
                "host": principal.host,
                "scopes": sorted(principal.scopes),
                "read_scope": principal.read,
                "capabilities": CAPABILITIES,
            }
        )

    @authed("append")
    async def put_host(request: Request, principal: Principal) -> Response:
        body = await read_json(request)
        # Old clients send a host kind. The server ignores it.
        info: dict[str, Any] = {}
        for name in ("home", "os"):
            if isinstance(body.get(name), str):
                info[name] = body[name][:4096]
        dirs = body.get("config_dirs")
        if isinstance(dirs, list):
            info["config_dirs"] = [str(d)[:4096] for d in dirs[:16]]
        # The server does not check the syntax of the ways to reach the host.
        # The client that attaches does.
        client = body.get("client")
        if isinstance(client, str) and len(client) <= 4096:
            info["client"] = client
        reach = body.get("reach")
        if isinstance(reach, list) and _reach_ok(cast(list[object], reach)):
            info["reach"] = reach
        harnesses = body.get("harnesses")
        if isinstance(harnesses, list) and _harnesses_ok(cast(list[object], harnesses)):
            info["harnesses"] = harnesses
        record = await run_in_threadpool(
            store.register_host,
            principal.account,
            principal.host,
            info,  # type: ignore[arg-type]
        )
        return JSONResponse(record)

    @authed("read")
    async def get_hosts(request: Request, principal: Principal) -> Response:
        hosts = await run_in_threadpool(store.list_hosts, principal.account)
        return JSONResponse({"hosts": hosts})

    @authed("read")
    async def get_workspaces(request: Request, principal: Principal) -> Response:
        rows = await run_in_threadpool(
            store.snapshot,
            lambda: store.list_workspaces(
                principal.account, principal.host, principal.read
            ),
        )
        return JSONResponse({"workspaces": rows})

    @authed("read")
    async def list_sessions(request: Request, principal: Principal) -> Response:
        q = request.query_params
        harness = q.get("harness")
        if harness is not None:
            validate_harness(harness)
        on_host = q.get("host")
        if on_host is not None:
            validate_host_name(on_host)
        limit = int_param(request, "limit", 200) or 200
        lease_host = q.get("lease_host")
        if lease_host is not None:
            validate_host_name(lease_host)
        statuses = choices(q.getlist("status"), (*STATUSES, "none"), "status")
        liveness = choices(
            q.getlist("liveness"), (*LIVENESS_STATES, "none"), "liveness"
        )
        cursor = q.get("cursor")
        before = decode_cursor(cursor) if cursor is not None else None
        parent = q.get("parent")
        if parent is not None:
            validate_session_id(parent)
        origin = q.get("origin")
        if origin is not None:
            validate_session_id(origin)
        wake = choices(q.getlist("wake"), ("pending",), "wake")
        project = q.get("project")
        if project is not None:
            validate_project_target(project)
        open_only = q.get("open") == "1"

        def page() -> tuple[
            list[SessionSummary], ListPosition | None, SessionSummary | None
        ]:
            found, at = store.list_sessions_page(
                principal.account,
                principal.host,
                principal.read,  # type: ignore[arg-type]
                harness=harness,
                on_host=on_host,
                workspace=q.get("workspace"),
                since=q.get("since"),
                title=q.get("title"),
                text=q.get("text") or None,
                statuses=statuses,
                open_only=open_only,
                lease_host=lease_host,
                liveness=liveness,
                limit=min(limit, 1000),
                before=before,
                top_level=q.get("top_level") == "1",
                parent=parent,
                origin=origin,
                wake_pending=wake is not None,
                project=project,
                projects=True,
            )
            root = (
                store.root_summary(
                    principal.account,
                    principal.host,
                    principal.read,  # type: ignore[arg-type]
                )
                if open_only and before is None
                else None
            )
            return found, at, root

        sessions, position, root = await run_in_threadpool(store.snapshot, page)
        body: SessionList = {"sessions": sessions}
        if position is not None:
            body["next"] = encode_cursor(position)
        if root is not None:
            body["root"] = root
        return JSONResponse(body)

    @authed("read")
    async def get_manifest(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        manifest = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.manifest(key),
            "manifest",
        )
        return JSONResponse(manifest)

    @authed("read")
    async def get_state(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        return JSONResponse(
            await run_in_threadpool(
                store.read_authorized,
                key,
                principal.host,
                principal.read,
                lambda: store.session_state_with_projects(
                    key,
                    principal.host,
                    principal.read,  # type: ignore[arg-type]
                ),
            )
        )

    @authed("append")
    async def post_project(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        project = validate_project_request(await read_json(request))
        event = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.add_project(
                key,
                principal.host,
                principal.read,  # type: ignore[arg-type]
                project,
            ),
        )
        log.info(
            "project %s/%s/%s seq=%d project=%s by=%s",
            principal.account,
            key.harness,
            key.session_id,
            event["seq"],
            event["project"],
            principal.host,
        )
        response: ProjectResponse = {"project": event}
        return JSONResponse(response)

    @authed("read")
    async def get_root(request: Request, principal: Principal) -> Response:
        body = await run_in_threadpool(
            store.get_root,
            principal.account,
            principal.host,
            principal.read,  # type: ignore[arg-type]
        )
        return JSONResponse(body)

    @authed("append")
    async def put_root(request: Request, principal: Principal) -> Response:
        # The root pointer changes what each list of the account shows.
        if principal.read != "all":
            return error("forbidden", "setting the root needs the read scope all")
        root = validate_root_request(await read_json(request))
        body = await run_in_threadpool(
            store.set_root,
            principal.account,
            principal.host,
            principal.read,  # type: ignore[arg-type]
            root,
        )
        log.info(
            "root %s seq=%d session=%s by=%s",
            principal.account,
            body["seq"],
            root["session_id"],
            principal.host,
        )
        return JSONResponse(body)

    @authed("append")
    async def post_meta(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        body = await read_json(request)
        w = writer(request, principal)
        await run_in_threadpool(
            store.write_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.add_metadata(key, w, body),
        )
        return JSONResponse({"ok": True})

    @authed("read")
    async def get_requests(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        view = request.query_params.get("view", "open")
        after = int_param(request, "after", 0) or 0
        if view not in ("open", "history", "pending") or after >= 2**63:
            raise ApiError("bad_request", "invalid request view or cursor")
        page = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.requests(key, view, after),
            "requests",
        )
        return JSONResponse(page)

    @authed("read", "append")
    async def post_request(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        change = validate_request_change(await read_json(request))
        if not limiter.add_bytes(
            principal.credential, len(json.dumps(change).encode())
        ):
            raise ApiError("rate_limited", "daily byte quota is used up")
        event = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.change_request(key, principal.host, change),
            "requests",
        )
        return JSONResponse(event)

    @authed("append")
    async def post_status(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        status = validate_status_request(await read_json(request))
        event = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.add_status(key, principal.host, status),
        )
        response: StatusResponse = {"status": event}
        return JSONResponse(response)

    @authed("append")
    async def put_heartbeat(request: Request, principal: Principal) -> Response:
        heartbeat = validate_heartbeat(await read_json(request, _HEARTBEAT_JSON_LIMIT))
        response = await run_in_threadpool(
            store.heartbeat,
            principal.account,
            principal.host,
            principal.read,  # type: ignore[arg-type]
            heartbeat,
        )
        return JSONResponse(response)

    @authed("append")
    async def post_surrender(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        body = await read_json(request)
        reserved_for = body.get("reserved_for")
        if reserved_for is not None:
            validate_host_name(str(reserved_for))
        state = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.surrender(key, principal.host, reserved_for),
        )
        return JSONResponse(state)

    @authed("read", "append")
    async def post_teleport(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        body = await read_json(request)
        workspace = validate_workspace(str(body.get("workspace", "")))
        w = Writer(principal.account, principal.host, workspace)
        revision = body.get("expected_revision")
        if revision is not None:
            if not isinstance(revision, str):
                raise ApiError("bad_request", "expected_revision must be a string")
            validate_sha256(revision)
        teleport_id = body.get("teleport_id")
        if teleport_id is not None:
            if not isinstance(teleport_id, str):
                raise ApiError("bad_request", "teleport_id must be a string")
            validate_id(teleport_id)
        event, state = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.teleport(
                key, w, bool(body.get("steal", False)), revision, teleport_id
            ),
        )
        return JSONResponse({"teleport": event, "session": state})

    @authed("read", "append")
    async def post_fork(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        body = await read_json(request)
        generation = validate_id(str(body.get("generation", "")))
        offset = body.get("offset")
        if not isinstance(offset, int):
            raise ApiError("bad_request", "offset must be an integer")
        event = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.create_fork(key, generation, offset, principal.host),
        )
        return JSONResponse(event)

    @authed("grant")
    async def post_grant(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        body = await read_json(request)
        host = validate_host_name(str(body.get("host", "")))
        await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.grant(key, host, principal.host),
        )
        return JSONResponse({"ok": True})

    @authed("append")
    async def post_generation(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        body = await read_json(request)
        path = validate_file_path(str(body.get("path", "")))
        cause = body.get("cause")
        parent = body.get("parent")
        if parent is not None:
            validate_id(str(parent))
        fork_offset = body.get("fork_offset", 0)
        if not isinstance(fork_offset, int):
            raise ApiError("bad_request", "fork_offset must be an integer")
        w = writer(request, principal)
        info = await run_in_threadpool(
            store.write_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.create_generation(key, path, w, cause, parent, fork_offset),
        )
        return JSONResponse(info)

    @authed("append")
    async def post_append(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        generation = validate_id(request.path_params["gen"])
        try:
            base_length = int(request.headers[HEADER_BASE_LENGTH])
            activity = int(request.headers.get(HEADER_ACTIVITY, "0"))
        except (KeyError, ValueError):
            raise ApiError(
                "bad_request", f"{HEADER_BASE_LENGTH} must be an integer"
            ) from None
        sha256 = validate_sha256(request.headers.get(HEADER_SHA256, ""))
        w = writer(request, principal)
        data = await read_data(request)
        if not limiter.add_bytes(principal.credential, len(data)):
            raise ApiError("rate_limited", "daily byte quota is used up")
        info, state = await run_in_threadpool(
            store.existing_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.append(
                key, generation, w, base_length, data, sha256, activity
            ),
        )
        return JSONResponse(
            {"generation": info["id"], "length": info["length"], "session": state}
        )

    @authed("read")
    async def get_generation(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        generation = validate_id(request.path_params["gen"])
        start = int_param(request, "start", 0) or 0
        end = int_param(request, "end", None)
        if end is None or end - start > settings.max_body:
            end = start + settings.max_body
        data = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.read_log(key, generation, start, end),
            f"log:{generation}",
        )
        return Response(data, media_type="application/octet-stream")

    @authed("read")
    async def get_text(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        generations = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.log_generations(key),
        )
        coverage = await run_in_threadpool(
            store.search_index().coverage, list(generations)
        )
        body: TextCoverageList = {"generations": {}}
        for gen, (path, length, fork_offset) in generations.items():
            found = coverage.get(gen)
            body["generations"][gen] = {
                "path": path,
                "length": length,
                "fork_offset": fork_offset,
                "extractor": found["extractor"] if found is not None else "",
                "end": found["end"] if found is not None else fork_offset,
            }
        return JSONResponse(body)

    @authed("read")
    async def get_passages(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        generation = validate_id(request.path_params["gen"])
        start = int_param(request, "start", 0) or 0
        end = int_param(request, "end", None)
        limit = int_param(request, "limit", DEFAULT_PASSAGE_READ)
        if limit is None or limit < 1:
            raise ApiError("bad_request", "limit must be at least 1")
        limit = min(limit, MAX_PASSAGE_READ)
        body = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.read_passages(key, generation, start, end, limit),
            f"text:{generation}",
        )
        return JSONResponse(body)

    @authed("append", "read")
    async def put_text(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        generation = validate_id(request.path_params["gen"])
        data = await read_data(request)
        try:
            raw = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ApiError("bad_request", f"invalid JSON: {exc}") from None
        if not isinstance(raw, dict):
            raise ApiError("bad_request", "the body must be a JSON object")
        upload = validate_text_upload(cast(dict[str, Any], raw))
        if not limiter.add_bytes(principal.credential, len(data)):
            raise ApiError("rate_limited", "daily byte quota is used up")
        fork_offset, length = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.text_target(key, generation),
        )
        owner = Owner(key.account, key.harness, key.session_id)
        try:
            coverage = await run_in_threadpool(
                store.search_index().put_text,
                owner,
                generation,
                fork_offset,
                length,
                upload,
            )
        except TextGap as exc:
            return error(
                "text_gap",
                str(exc),
                {"coverage": {"extractor": upload["extractor"], "end": exc.end}},
            )
        except BadRange as exc:
            raise ApiError("bad_request", str(exc)) from None
        return JSONResponse(coverage)

    @authed("read")
    async def get_search(request: Request, principal: Principal) -> Response:
        q = request.query_params
        query = q.get("q", "")
        if not 1 <= len(query) <= MAX_SEARCH_QUERY:
            raise ApiError(
                "bad_request", f"q must have 1 to {MAX_SEARCH_QUERY} characters"
            )
        mode = q.get("mode", "text")
        if mode not in SEARCH_MODES:
            raise ApiError("bad_request", f"mode must be one of {list(SEARCH_MODES)}")
        limit = min(int_param(request, "limit", 50) or 50, MAX_SEARCH_LIMIT)
        harness = q.get("harness")
        if harness is not None:
            validate_harness(harness)
        body = await run_in_threadpool(
            finder.search,
            principal.account,
            principal.host,
            principal.read,  # type: ignore[arg-type]
            query,
            mode,  # type: ignore[arg-type]
            limit,
            harness,
        )
        return JSONResponse(body)

    @authed("append")
    async def put_blob(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        path = validate_file_path(blob_path(request))
        sha256 = validate_sha256(request.headers.get(HEADER_SHA256, ""))
        w = writer(request, principal)
        data = await read_data(request)
        if not limiter.add_bytes(principal.credential, len(data)):
            raise ApiError("rate_limited", "daily byte quota is used up")
        version = await run_in_threadpool(
            store.write_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.put_blob(key, path, w, data, sha256),
        )
        return JSONResponse(version)

    @authed("read")
    async def get_blob(request: Request, principal: Principal) -> Response:
        key = session_key(request, principal)
        path = validate_file_path(blob_path(request))
        version = int_param(request, "version", None)
        data = await run_in_threadpool(
            store.read_authorized,
            key,
            principal.host,
            principal.read,
            lambda: store.read_blob(key, path, version),
            f"blob:{path}",
        )
        return Response(data, media_type="application/octet-stream")

    @authed("wake")
    async def post_wake(request: Request, principal: Principal) -> Response:
        harness = validate_harness(request.path_params["harness"])
        body = validate_wake_request(await read_json(request))
        key = SessionKey(principal.account, harness, body["session"])
        pending = body.get("pending", 0)
        reopen = body.get("reopen")
        if reopen is not None and "reopen" not in principal.scopes:
            return error("forbidden", "missing scope: reopen")

        def log_wake(verdict: str) -> None:
            log.info(
                "wake %s/%s/%s handle=%s pending=%d reopen_by=%s verdict=%s",
                key.account,
                key.harness,
                key.session_id,
                body.get("handle", "-"),
                pending,
                reopen["by"] if reopen is not None else "-",
                verdict,
            )

        try:
            verdict = await run_in_threadpool(
                store.wake, key, pending, reopen, principal.host
            )
        except StoreError as exc:
            log_wake(exc.code)
            raise
        log_wake(verdict)
        response: WakeResponse = {"verdict": verdict}
        return JSONResponse(response)

    def launch_target(request: Request) -> tuple[str, str]:
        return (
            validate_harness(request.path_params["harness"]),
            validate_id(request.path_params["launch"]),
        )

    def log_launch(
        principal: Principal, harness: str, launch: str, action: str, result: str
    ) -> None:
        log.info(
            "launch %s/%s/%s %s by=%s result=%s",
            principal.account,
            harness,
            launch,
            action,
            principal.host,
            result,
        )

    async def change_launch(
        principal: Principal,
        harness: str,
        launch: str,
        action: str,
        operation: Callable[[], Launch],
    ) -> Response:
        try:
            body = await run_in_threadpool(operation)
        except StoreError as exc:
            log_launch(principal, harness, launch, action, exc.code)
            raise
        log_launch(principal, harness, launch, action, body["state"])
        return JSONResponse(body)

    @authed("launch")
    async def post_launch(request: Request, principal: Principal) -> Response:
        harness = validate_harness(request.path_params["harness"])
        body = validate_launch_request(await read_json(request, _LAUNCH_JSON_LIMIT))

        def log_request(result: str, launch: str = "-") -> None:
            log.info(
                "launch %s/%s/%s request host=%s by=%s parent=%s origin=%s "
                "project=%s result=%s",
                principal.account,
                harness,
                launch,
                body["host"],
                principal.host,
                body.get("parent", "-"),
                body.get("origin", "-"),
                body.get("project", "-"),
                result,
            )

        try:
            response = await run_in_threadpool(
                store.launch, principal.account, harness, principal.host, body
            )
        except StoreError as exc:
            log_request(exc.code)
            raise
        log_request(response["verdict"], response["launch"])
        return JSONResponse(response)

    @authed()
    async def get_launch(request: Request, principal: Principal) -> Response:
        if not principal.scopes & {"read", "launch"}:
            return error("forbidden", "missing scope: read or launch")
        harness, launch = launch_target(request)
        body = await run_in_threadpool(
            store.get_launch, principal.account, harness, launch
        )
        return JSONResponse(body)

    @authed("launch")
    async def delete_launch(request: Request, principal: Principal) -> Response:
        harness, launch = launch_target(request)
        return await change_launch(
            principal,
            harness,
            launch,
            "cancel",
            lambda: store.cancel_launch(principal.account, harness, launch),
        )

    @authed("append")
    async def get_launches(request: Request, principal: Principal) -> Response:
        harness = validate_harness(request.path_params["harness"])
        if request.query_params.get("state") != "pending":
            raise ApiError("bad_request", "state must be pending")
        launches = await run_in_threadpool(
            store.pending_launches, principal.account, harness, principal.host
        )
        response: LaunchList = {"launches": launches}
        return JSONResponse(response)

    # The launcher's routes act only on the launches for the credential's
    # host. A launch for another host gets the same 404 as a missing one.
    @authed("append")
    async def post_claim(request: Request, principal: Principal) -> Response:
        harness, launch = launch_target(request)
        return await change_launch(
            principal,
            harness,
            launch,
            "claim",
            lambda: store.claim_launch(
                principal.account, harness, principal.host, launch
            ),
        )

    @authed("append")
    async def post_link(request: Request, principal: Principal) -> Response:
        harness, launch = launch_target(request)
        session = validate_launch_session(await read_json(request))
        return await change_launch(
            principal,
            harness,
            launch,
            f"link session={session}",
            lambda: store.link_launch(
                principal.account, harness, principal.host, launch, session
            ),
        )

    @authed("append")
    async def post_fail(request: Request, principal: Principal) -> Response:
        harness, launch = launch_target(request)
        reason = validate_launch_failure(await read_json(request))
        return await change_launch(
            principal,
            harness,
            launch,
            "fail",
            lambda: store.fail_launch(
                principal.account, harness, principal.host, launch, reason
            ),
        )

    s = f"{API_PREFIX}/sessions/{{harness}}/{{sid}}"
    launches = f"{API_PREFIX}/launch/{{harness}}"
    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route(f"{API_PREFIX}/whoami", whoami, methods=["GET"]),
        Route(f"{API_PREFIX}/hosts/self", put_host, methods=["PUT"]),
        Route(f"{API_PREFIX}/hosts/self/heartbeat", put_heartbeat, methods=["PUT"]),
        Route(f"{API_PREFIX}/hosts", get_hosts, methods=["GET"]),
        Route(f"{API_PREFIX}/workspaces", get_workspaces, methods=["GET"]),
        Route(f"{API_PREFIX}/sessions", list_sessions, methods=["GET"]),
        Route(f"{API_PREFIX}/search", get_search, methods=["GET"]),
        Route(f"{API_PREFIX}/root", get_root, methods=["GET"]),
        Route(f"{API_PREFIX}/root", put_root, methods=["PUT"]),
        Route(f"{API_PREFIX}/wake/{{harness}}", post_wake, methods=["POST"]),
        Route(launches, post_launch, methods=["POST"]),
        Route(launches, get_launches, methods=["GET"]),
        Route(f"{launches}/{{launch}}", get_launch, methods=["GET"]),
        Route(f"{launches}/{{launch}}", delete_launch, methods=["DELETE"]),
        Route(f"{launches}/{{launch}}/claim", post_claim, methods=["POST"]),
        Route(f"{launches}/{{launch}}/link", post_link, methods=["POST"]),
        Route(f"{launches}/{{launch}}/fail", post_fail, methods=["POST"]),
        Route(s, get_manifest, methods=["GET"]),
        Route(f"{s}/state", get_state, methods=["GET"]),
        Route(f"{s}/meta", post_meta, methods=["POST"]),
        Route(f"{s}/requests", get_requests, methods=["GET"]),
        Route(f"{s}/requests", post_request, methods=["POST"]),
        Route(f"{s}/status", post_status, methods=["POST"]),
        Route(f"{s}/project", post_project, methods=["POST"]),
        Route(f"{s}/lease/surrender", post_surrender, methods=["POST"]),
        Route(f"{s}/teleports", post_teleport, methods=["POST"]),
        Route(f"{s}/forks", post_fork, methods=["POST"]),
        Route(f"{s}/grants", post_grant, methods=["POST"]),
        Route(f"{s}/generations", post_generation, methods=["POST"]),
        Route(f"{s}/generations/{{gen}}/append", post_append, methods=["POST"]),
        Route(f"{s}/generations/{{gen}}", get_generation, methods=["GET"]),
        Route(f"{s}/generations/{{gen}}/text", put_text, methods=["PUT"]),
        Route(f"{s}/generations/{{gen}}/text", get_passages, methods=["GET"]),
        Route(f"{s}/text", get_text, methods=["GET"]),
        Route(f"{s}/blobs/{{path:path}}", put_blob, methods=["PUT"]),
        Route(f"{s}/blobs/{{path:path}}", get_blob, methods=["GET"]),
    ]
    # AccountSources logs its errors when it loads the files.

    async def sweep_launches() -> None:
        while True:
            try:
                await run_in_threadpool(store.expire_launch_claims)
            except Exception:
                log.exception("the sweep of expired launch claims failed")
            await asyncio.sleep(settings.launch_sweep_seconds)

    def checkpoint() -> None:
        start = time.monotonic()
        try:
            done = store.checkpoint()
        except sqlite3.Error:
            log.exception("the checkpoint at shutdown failed")
            return
        log.info(
            "checkpoint at shutdown: %.3fs%s",
            time.monotonic() - start,
            "" if done else " (not complete: a reader or a writer was busy)",
        )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        task = asyncio.create_task(sweep_launches())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            # The server handles no more requests here. Flush queued read audit
            # rows and empty the WAL files, so that the next start does not
            # read them (see `Store.checkpoint`).
            await run_in_threadpool(checkpoint)

    return Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[
            Middleware(
                _RequestLog,
                slow_seconds=settings.slow_request_seconds,
                metrics=metrics,
            )
        ],
    )
