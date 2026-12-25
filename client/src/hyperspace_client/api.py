"""A small client for the Hyperspace HTTP API."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from typing import Any, Self, cast
from urllib.parse import quote

import httpx
import zstandard

from hyperspace_protocol import (
    API_PREFIX,
    CAP_LIST_CURSOR,
    CAP_REQUESTS,
    CAP_RESTORE_PRECONDITION,
    CAP_WORKSPACE_UTF8,
    HEADER_ACTIVITY,
    HEADER_BASE_LENGTH,
    HEADER_SHA256,
    HEADER_WORKSPACE,
    HEADER_WORKSPACE_UTF8,
    AppendResponse,
    BlobVersion,
    ForkEvent,
    GenerationCause,
    GenerationInfo,
    GenerationText,
    HeartbeatRequest,
    HeartbeatResponse,
    HostInfo,
    Launch,
    LaunchRequest,
    LaunchResponse,
    Manifest,
    ProjectEvent,
    ProjectRequest,
    RequestChange,
    RequestEvent,
    RequestPage,
    RootBody,
    RootRequest,
    SearchMode,
    SearchResponse,
    SessionList,
    SessionMetadata,
    SessionStateBody,
    SessionSummary,
    StatusEvent,
    StatusRequest,
    TeleportResponse,
    TextCoverage,
    TextCoverageList,
    TextUpload,
    WakeRequestBody,
    WakeResponse,
    encode_workspace,
    validate_workspace,
)

# The longest wait for the response to a session list. A server with slow
# storage can need much more time for a list than for other requests.
LIST_TIMEOUT = 120.0
# The largest page of the session list that a server gives.
MAX_PAGE = 1000
# A pass through the session list stops after this many pages. A server
# that works correctly never gives so many pages.
MAX_PAGES = 10_000

log = logging.getLogger("hyperspace")


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(f"{status} {code}: {detail}" if detail else f"{status} {code}")
        self.status = status
        self.code = code
        self.detail = detail


class NotFound(ApiError):
    pass


class AppendConflict(ApiError):
    """The generation's length is not the base length of the append."""

    def __init__(self, length: int, session: SessionStateBody | None) -> None:
        super().__init__(409, "conflict", f"generation length is {length}")
        self.length = length
        self.session = session


class TextGap(ApiError):
    """`409 text_gap`: a text upload does not start at the coverage end of
    the generation. The client continues from `end`."""

    def __init__(self, detail: str, end: int) -> None:
        super().__init__(409, "text_gap", detail)
        self.end = end


class StatusConflict(ApiError):
    """`409 stale_status`: the base of a status write is not the latest
    event. `current` is the latest event, or None if there is none."""

    def __init__(self, detail: str, current: StatusEvent | None) -> None:
        super().__init__(409, "stale_status", detail)
        self.current = current


class ProjectConflict(ApiError):
    """`409 stale_project`: the base of a project write is not the latest
    event. `current` is the latest event, or None if there is none."""

    def __init__(self, detail: str, current: ProjectEvent | None) -> None:
        super().__init__(409, "stale_project", detail)
        self.current = current


class Api:
    def __init__(
        self,
        url: str,
        token: str,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        list_timeout: float = LIST_TIMEOUT,
    ) -> None:
        """`client`, if given, is an HTTP client with the base URL (including
        the API prefix) and the Authorization header already set. Tests use
        it to talk to an in-process server. `list_timeout` is the read
        timeout of the session list; `timeout` applies to all else."""
        self._timeout = timeout
        self.list_timeout = list_timeout
        self._client = client or httpx.Client(
            base_url=url + API_PREFIX,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
        self._zstd = zstandard.ZstdCompressor(level=3)
        self._capabilities: set[str] | None = None
        # Do not put a credential in the state database. A rotation causes
        # safe cache misses, and cannot reuse another account's cache.
        self.cache_identity = hashlib.sha256((url + "\n" + token).encode()).hexdigest()
        # The server without the credential. State that must survive a
        # rotation, such as a pending restore, uses this identity.
        self.server_identity = hashlib.sha256(url.encode()).hexdigest()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @staticmethod
    def _raise(response: httpx.Response) -> None:
        if response.is_success:
            return
        try:
            body: dict[str, Any] = response.json()
        except ValueError:
            body = {}
        code = str(body.get("error", "error"))
        detail = str(body.get("detail", response.text[:200]))
        if response.status_code == 409 and code == "conflict":
            raise AppendConflict(int(body.get("length", 0)), body.get("session"))
        if response.status_code == 409 and code == "text_gap":
            coverage = body.get("coverage") or {}
            raise TextGap(detail, int(coverage.get("end", 0)))
        if response.status_code == 409 and code == "stale_status":
            raise StatusConflict(detail, body.get("status"))
        if response.status_code == 409 and code == "stale_project":
            raise ProjectConflict(detail, body.get("project"))
        if response.status_code == 404:
            raise NotFound(404, code, detail)
        raise ApiError(response.status_code, code, detail)

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._client.request(method, path, **kwargs)
        self._raise(response)
        return response.json()

    @staticmethod
    def _s(harness: str, sid: str) -> str:
        return f"/sessions/{harness}/{sid}"

    # --- Identity and hosts ----------------------------------------------

    def whoami(self) -> dict[str, Any]:
        body = cast(dict[str, Any], self._json("GET", "/whoami"))
        self._capabilities = set(body.get("capabilities", []))
        return body

    def has_capability(self, capability: str) -> bool:
        if self._capabilities is None:
            self.whoami()
        return capability in (self._capabilities or set())

    def require_capability(self, capability: str) -> None:
        if not self.has_capability(capability):
            raise ApiError(400, "upgrade_required", f"server must support {capability}")

    def _workspace_headers(self, workspace: str) -> dict[str, str]:
        validate_workspace(workspace)
        if self._capabilities is None:
            self.whoami()
        if CAP_WORKSPACE_UTF8 in (self._capabilities or set()):
            return {HEADER_WORKSPACE_UTF8: encode_workspace(workspace)}
        if all(32 <= ord(c) < 127 for c in workspace):
            return {HEADER_WORKSPACE: workspace}
        self.require_capability(CAP_WORKSPACE_UTF8)
        raise AssertionError("unreachable")

    def register_host(self, info: HostInfo) -> dict[str, Any]:
        # A server before the launcher options spec refuses a registration
        # without a valid `kind`. The value has no meaning.
        body = {**info, "kind": "workstation"}
        return cast(dict[str, Any], self._json("PUT", "/hosts/self", json=body))

    def hosts(self) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._json("GET", "/hosts")["hosts"])

    def heartbeat(self, request: HeartbeatRequest) -> HeartbeatResponse:
        return cast(
            HeartbeatResponse, self._json("PUT", "/hosts/self/heartbeat", json=request)
        )

    def wake(self, harness: str, body: WakeRequestBody) -> WakeResponse:
        return cast(
            WakeResponse,
            self._json("POST", f"/wake/{quote(harness, safe='')}", json=body),
        )

    def launch(self, harness: str, body: LaunchRequest) -> LaunchResponse:
        return cast(
            LaunchResponse,
            self._json("POST", f"/launch/{quote(harness, safe='')}", json=body),
        )

    def get_launch(self, harness: str, launch: str) -> Launch:
        return cast(Launch, self._json("GET", self._launch_path(harness, launch)))

    @staticmethod
    def _launch_path(harness: str, launch: str) -> str:
        return f"/launch/{quote(harness, safe='')}/{quote(launch, safe='')}"

    def cancel_launch(self, harness: str, launch: str) -> Launch:
        return cast(Launch, self._json("DELETE", self._launch_path(harness, launch)))

    def pending_launches(self, harness: str) -> list[Launch]:
        return cast(
            list[Launch],
            self._json(
                "GET", f"/launch/{quote(harness, safe='')}", params={"state": "pending"}
            )["launches"],
        )

    def claim_launch(self, harness: str, launch: str) -> Launch:
        return cast(
            Launch, self._json("POST", self._launch_path(harness, launch) + "/claim")
        )

    def link_launch(self, harness: str, launch: str, session: str) -> None:
        self._json(
            "POST",
            self._launch_path(harness, launch) + "/link",
            json={"session": session},
        )

    def fail_launch(self, harness: str, launch: str, reason: str) -> None:
        self._json(
            "POST",
            self._launch_path(harness, launch) + "/fail",
            json={"reason": reason},
        )

    # --- Sessions ----------------------------------------------------------

    def session_page(self, **filters: str | list[str]) -> SessionList:
        """One page of the session list. A filter with a list value repeats
        the query parameter. The request is not sent again after a timeout:
        the server can still do the work of the first request."""
        params = {k: v for k, v in filters.items() if v}
        # A (connect, read, write, pool) tuple, not an httpx.Timeout: the
        # client can be of a different httpx-compatible package (the tests
        # use the httpx2 client of Starlette), and that package refuses an
        # httpx.Timeout.
        request = self._client.build_request(
            "GET",
            "/sessions",
            params=params,
            timeout=(self._timeout, self.list_timeout, self._timeout, self._timeout),
        )
        response = self._client.send(request)
        self._raise(response)
        return cast(SessionList, response.json())

    def sessions(self, **filters: str | list[str]) -> list[SessionSummary]:
        """The sessions of one page of the session list."""
        return self.session_page(**filters)["sessions"]

    def all_sessions(
        self, page_size: int | None = None, **filters: str | list[str]
    ) -> Iterator[SessionSummary]:
        """Every session that matches the filters, newest first, in pages of
        `page_size` (default `MAX_PAGE`) sessions.

        A server without `list-cursor` ignores `cursor=` and gives the first
        page again. Thus the client sends `cursor=` only to a server that
        advertises the capability. To a server without it, it sends one
        request for `MAX_PAGE` sessions, the most that such a server gives.
        The pass also stops at a page with no `next`, or with a `next` that
        an earlier page gave, and after `MAX_PAGES` pages with a warning."""
        for page in self._pages(page_size, filters):
            yield from page["sessions"]

    def sessions_and_root(
        self, page_size: int | None = None, **filters: str | list[str]
    ) -> tuple[list[SessionSummary], SessionSummary | None]:
        """`all_sessions`, and the root entry of the first page: with
        `open=1`, a server with `projects` gives the root session."""
        sessions: list[SessionSummary] = []
        root: SessionSummary | None = None
        for i, page in enumerate(self._pages(page_size, filters)):
            if i == 0:
                root = page.get("root")
            sessions.extend(page["sessions"])
        return sessions, root

    def _pages(
        self, page_size: int | None, filters: dict[str, str | list[str]]
    ) -> Iterator[SessionList]:
        if not self.has_capability(CAP_LIST_CURSOR):
            yield self.session_page(**filters, limit=str(MAX_PAGE))
            return
        params: dict[str, str | list[str]] = {
            **filters,
            "limit": str(page_size or MAX_PAGE),
        }
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            page = self.session_page(**params)
            yield page
            cursor = page.get("next")
            if cursor is None or cursor in seen:
                return
            seen.add(cursor)
            params["cursor"] = cursor
        log.warning("session list: stopped after %d pages", MAX_PAGES)

    def manifest(self, harness: str, sid: str) -> Manifest:
        return cast(Manifest, self._json("GET", self._s(harness, sid)))

    def state(self, harness: str, sid: str) -> SessionStateBody:
        return cast(
            SessionStateBody, self._json("GET", self._s(harness, sid) + "/state")
        )

    def add_project(
        self, harness: str, sid: str, request: ProjectRequest
    ) -> ProjectEvent:
        body = self._json("POST", self._s(harness, sid) + "/project", json=request)
        return cast(ProjectEvent, body["project"])

    def root(self) -> RootBody:
        return cast(RootBody, self._json("GET", "/root"))

    def set_root(self, request: RootRequest) -> RootBody:
        return cast(RootBody, self._json("PUT", "/root", json=request))

    def change_request(
        self, harness: str, sid: str, change: RequestChange
    ) -> RequestEvent:
        self.require_capability(CAP_REQUESTS)
        return cast(
            RequestEvent,
            self._json("POST", self._s(harness, sid) + "/requests", json=change),
        )

    def requests(
        self, harness: str, sid: str, view: str = "open"
    ) -> Iterator[RequestEvent]:
        self.require_capability(CAP_REQUESTS)
        after = 0
        while True:
            page = cast(
                RequestPage,
                self._json(
                    "GET",
                    self._s(harness, sid) + "/requests",
                    params={"view": view, "after": after},
                ),
            )
            yield from page["requests"]
            if "next" not in page:
                return
            if page["next"] <= after:
                raise ApiError(500, "invalid_cursor")
            after = page["next"]

    def add_status(self, harness: str, sid: str, request: StatusRequest) -> StatusEvent:
        body = self._json("POST", self._s(harness, sid) + "/status", json=request)
        return cast(StatusEvent, body["status"])

    def add_metadata(
        self, harness: str, sid: str, workspace: str, metadata: SessionMetadata
    ) -> None:
        self._json(
            "POST",
            self._s(harness, sid) + "/meta",
            json=metadata,
            headers=self._workspace_headers(workspace),
        )

    # --- Logs --------------------------------------------------------------

    def create_generation(
        self,
        harness: str,
        sid: str,
        workspace: str,
        path: str,
        cause: GenerationCause,
        parent: str | None = None,
        fork_offset: int = 0,
    ) -> GenerationInfo:
        body: dict[str, Any] = {"path": path, "cause": cause}
        if parent is not None:
            body["parent"] = parent
            body["fork_offset"] = fork_offset
        return cast(
            GenerationInfo,
            self._json(
                "POST",
                self._s(harness, sid) + "/generations",
                json=body,
                headers=self._workspace_headers(workspace),
            ),
        )

    def append(
        self,
        harness: str,
        sid: str,
        workspace: str,
        generation: str,
        base_length: int,
        data: bytes,
        activity: int,
    ) -> AppendResponse:
        headers = {
            **self._workspace_headers(workspace),
            HEADER_BASE_LENGTH: str(base_length),
            HEADER_SHA256: hashlib.sha256(data).hexdigest(),
            HEADER_ACTIVITY: str(activity),
            "Content-Encoding": "zstd",
            "Content-Type": "application/octet-stream",
        }
        return cast(
            AppendResponse,
            self._json(
                "POST",
                self._s(harness, sid) + f"/generations/{generation}/append",
                content=self._zstd.compress(data),
                headers=headers,
            ),
        )

    def read_log(
        self, harness: str, sid: str, generation: str, start: int, end: int
    ) -> bytes:
        response = self._client.get(
            self._s(harness, sid) + f"/generations/{generation}",
            params={"start": start, "end": end},
        )
        self._raise(response)
        return response.content

    # --- Search ------------------------------------------------------------

    def text_coverage(self, harness: str, sid: str) -> dict[str, GenerationText]:
        """The coverage of each generation of the logs of the session."""
        body = cast(
            TextCoverageList, self._json("GET", self._s(harness, sid) + "/text")
        )
        return body["generations"]

    def put_text(
        self, harness: str, sid: str, generation: str, upload: TextUpload
    ) -> TextCoverage:
        """Send the passages of a range of a generation. Raise `TextGap`."""
        data = json.dumps(upload).encode()
        return cast(
            TextCoverage,
            self._json(
                "PUT",
                self._s(harness, sid) + f"/generations/{generation}/text",
                content=self._zstd.compress(data),
                headers={
                    "Content-Encoding": "zstd",
                    "Content-Type": "application/json",
                },
            ),
        )

    def search(
        self,
        query: str,
        mode: SearchMode = "text",
        limit: int | None = None,
        harness: str | None = None,
    ) -> SearchResponse:
        params: dict[str, str] = {"q": query, "mode": mode}
        if limit is not None:
            params["limit"] = str(limit)
        if harness is not None:
            params["harness"] = harness
        return cast(SearchResponse, self._json("GET", "/search", params=params))

    # --- Blobs -------------------------------------------------------------

    def put_blob(
        self, harness: str, sid: str, workspace: str, path: str, data: bytes
    ) -> BlobVersion:
        headers = {
            **self._workspace_headers(workspace),
            HEADER_SHA256: hashlib.sha256(data).hexdigest(),
            "Content-Encoding": "zstd",
            "Content-Type": "application/octet-stream",
        }
        return cast(
            BlobVersion,
            self._json(
                "PUT",
                self._s(harness, sid) + f"/blobs/{quote(path, safe='/')}",
                content=self._zstd.compress(data),
                headers=headers,
            ),
        )

    def read_blob(
        self, harness: str, sid: str, path: str, version: int | None = None
    ) -> bytes:
        params = {"version": version} if version is not None else {}
        response = self._client.get(
            self._s(harness, sid) + f"/blobs/{quote(path, safe='/')}", params=params
        )
        self._raise(response)
        return response.content

    # --- Leases, teleports, grants, forks ------------------------------------

    def surrender(
        self, harness: str, sid: str, reserved_for: str | None
    ) -> SessionStateBody:
        body = {"reserved_for": reserved_for} if reserved_for else {}
        return cast(
            SessionStateBody,
            self._json("POST", self._s(harness, sid) + "/lease/surrender", json=body),
        )

    def teleport(
        self,
        harness: str,
        sid: str,
        workspace: str,
        steal: bool,
        expected_revision: str | None = None,
        teleport_id: str | None = None,
    ) -> TeleportResponse:
        body: dict[str, Any] = {"workspace": workspace, "steal": steal}
        if expected_revision is not None:
            self.require_capability(CAP_RESTORE_PRECONDITION)
            body["expected_revision"] = expected_revision
        if teleport_id is not None:
            body["teleport_id"] = teleport_id
        return cast(
            TeleportResponse,
            self._json(
                "POST",
                self._s(harness, sid) + "/teleports",
                json=body,
            ),
        )

    def grant(self, harness: str, sid: str, host: str) -> None:
        self._json("POST", self._s(harness, sid) + "/grants", json={"host": host})

    def fork(self, harness: str, sid: str, generation: str, offset: int) -> ForkEvent:
        return cast(
            ForkEvent,
            self._json(
                "POST",
                self._s(harness, sid) + "/forks",
                json={"generation": generation, "offset": offset},
            ),
        )
