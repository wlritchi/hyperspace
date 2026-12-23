# vim: filetype=python
"""Slow requests over HTTP: a slow list does not stop writes, and the
request log shows the duration and the waits of slow requests."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from _hs import Server, make_server
from framelog import FrameLog
from search import Owner
from store import SessionKey, Store, Writer

SID = "20e924a9-68b5-48d3-b1a4-15aa285980fd"
S = f"/v1/sessions/claude-code/{SID}"
WS = "/home/wlritchi/hyperspace"
WAIT = 10
# Longer than WAIT, so that a request that blocks fails before the hold ends.
HOLD = 3 * WAIT


def headers(server: Server, who: str = "laptop") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {server.tokens[who]}",
        "Hyperspace-Workspace": WS,
    }


def test_a_slow_list_does_not_stop_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server(tmp_path / "data")
    listing, release = threading.Event(), threading.Event()
    original = Store.list_sessions_page

    def slow_list(self: Store, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        listing.set()
        release.wait(HOLD)
        return result

    monkeypatch.setattr(Store, "list_sessions_page", slow_list)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver"
        ) as client:
            meta = await client.post(
                S + "/meta", headers=headers(server), json={"title": "first"}
            )
            assert meta.status_code == 200
            pending = asyncio.create_task(
                client.get("/v1/sessions", headers=headers(server))
            )
            try:
                assert await asyncio.to_thread(listing.wait, WAIT)
                # The list holds its read transaction open.
                write = client.post(
                    S + "/meta", headers=headers(server), json={"title": "second"}
                )
                assert (await asyncio.wait_for(write, WAIT)).status_code == 200
                state = client.get(S + "/state", headers=headers(server))
                assert (await asyncio.wait_for(state, WAIT)).status_code == 200
            finally:
                release.set()
            response = await pending
            assert response.status_code == 200
            # The list has the snapshot from its start.
            assert response.json()["sessions"][0]["metadata"]["title"] == "first"
            response = await client.get("/v1/sessions", headers=headers(server))
            assert response.json()["sessions"][0]["metadata"]["title"] == "second"

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        server.close()


def test_the_request_log_shows_slow_requests_and_writer_waits(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(tmp_path / "data", slow_request_seconds=0.2)
    caplog.set_level(logging.DEBUG, logger="hyperspace")
    client = server.api("laptop")._client
    holding = threading.Event()

    def hold() -> None:
        with server.store._tx():
            holding.set()
            time.sleep(0.4)

    try:
        assert client.get("/whoami").status_code == 200
        holder = threading.Thread(target=hold)
        holder.start()
        assert holding.wait(WAIT)
        response = client.post(
            f"/sessions/claude-code/{SID}/meta?title=private",
            headers={"Hyperspace-Workspace": WS},
            json={"title": "a private title"},
        )
        holder.join(WAIT)
        assert response.status_code == 200
    finally:
        server.close()

    records = [r for r in caplog.records if r.name == "hyperspace"]
    fast = [r for r in records if "/v1/whoami" in r.getMessage()]
    assert [r.levelno for r in fast] == [logging.DEBUG]
    assert "host=laptop" in fast[0].getMessage()
    slow = [r for r in records if r.getMessage().startswith("slow request POST")]
    assert len(slow) == 1
    assert slow[0].levelno == logging.INFO
    message = slow[0].getMessage()
    assert f"'/v1/sessions/claude-code/{SID}/meta'" in message
    assert "status=200" in message
    wait = float(message.split("writer_wait=")[1].split("s")[0])
    assert wait >= 0.3
    for record in records:
        text = record.getMessage()
        assert server.tokens["laptop"] not in text
        assert "private" not in text


def test_audited_reads_stay_fast_while_slow_storage_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With slow storage on appends, audited reads (manifest, log, passages,
    blob, search) answer in the time of an unaudited state read with zero
    writer wait, and all audit rows are flushed."""
    server = make_server(tmp_path / "data", slow_request_seconds=5.0)
    caplog.set_level(logging.DEBUG, logger="hyperspace")
    key = SessionKey("default", "claude-code", SID)
    writer = Writer("default", "laptop", WS)
    gen = server.store.create_generation(key, "transcript.jsonl", writer, "root")["id"]
    seed = b'{"msg":"needle in transcript"}\n'
    server.store.append(key, gen, writer, 0, seed, hashlib.sha256(seed).hexdigest(), 1)
    blob = b"blob payload"
    server.store.put_blob(
        key, "tool-results/out.txt", writer, blob, hashlib.sha256(blob).hexdigest()
    )
    server.store.search_index().put_text(
        owner=Owner("default", "claude-code", SID),
        generation=gen,
        fork_offset=0,
        length=len(seed),
        upload={
            "extractor": "test/1",
            "start": 0,
            "end": len(seed),
            "passages": [
                {"start": 0, "end": len(seed), "role": "user", "text": "needle"}
            ],
        },
    )

    # Simulate slow storage fsync on every append (0.35 s per append).
    real_append = FrameLog.append
    in_slow_append = threading.Event()
    stop = threading.Event()

    def slow_append(self: FrameLog, data: bytes, first_frame: bool) -> tuple[int, int]:
        in_slow_append.set()
        time.sleep(0.35)
        return real_append(self, data, first_frame)

    monkeypatch.setattr(FrameLog, "append", slow_append)

    offset = len(seed)

    def appender() -> None:
        nonlocal offset
        i = 0
        while not stop.is_set():
            chunk = f'{{"n":{i}}}\n'.encode()
            server.store.existing_authorized(
                key,
                "laptop",
                "all",
                lambda c=chunk, o=offset: server.store.append(
                    key, gen, writer, o, c, hashlib.sha256(c).hexdigest(), 1
                ),
            )
            offset += len(chunk)
            i += 1

    async def exercise() -> dict[str, float]:
        timings: dict[str, float] = {}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver"
        ) as client:
            h = headers(server)
            assert await asyncio.to_thread(in_slow_append.wait, WAIT)
            for name, url in [
                ("state", f"{S}/state"),
                ("manifest", S),
                ("log", f"{S}/generations/{gen}?start=0&end={len(seed)}"),
                ("passages", f"{S}/generations/{gen}/text"),
                ("blob", f"{S}/blobs/tool-results/out.txt"),
                ("search", "/v1/search?q=needle"),
            ]:
                t0 = time.monotonic()
                r = await client.get(url, headers=h)
                timings[name] = time.monotonic() - t0
                assert r.status_code == 200, (name, r.text)
        return timings

    try:
        with ThreadPoolExecutor(1) as pool:
            bg = pool.submit(appender)
            try:
                timings = asyncio.run(exercise())
            finally:
                stop.set()
            bg.result(WAIT)
        # Each audited read finishes far faster than one 0.35 s slow append.
        for name, elapsed in timings.items():
            assert elapsed < 0.25, (name, timings)
        # None of the read requests waited on the writer lock.
        read_logs = [
            r.getMessage()
            for r in caplog.records
            if r.name == "hyperspace" and "GET " in r.getMessage()
        ]
        assert len(read_logs) == 6
        for line in read_logs:
            assert "writer_wait=0.000s" in line, line
        server.store.flush_audit()
        whats = [
            r["what"]
            for r in server.store._db.execute(
                "SELECT what FROM read_audit ORDER BY id"
            ).fetchall()
        ]
        assert whats == [
            "manifest",
            f"log:{gen}",
            f"text:{gen}",
            "blob:tool-results/out.txt",
            "search",
        ]
    finally:
        stop.set()
        server.close()


def test_shutdown_flushes_queued_read_audit(tmp_path: Path) -> None:
    data = tmp_path / "data"
    server = make_server(data)
    server.close()
    # Build a server with a long flush interval so only lifespan shutdown flushes.
    from accounts import AccountSources
    from app import Settings, create_app

    store = Store(data, audit_flush_seconds=60.0)
    key = SessionKey("default", "claude-code", SID)
    store.add_metadata(key, Writer("default", "laptop", WS), {"title": "hello"})
    accounts = AccountSources(data / "accounts.toml", data / "accounts.d")
    app = create_app(store, accounts, Settings(data_dir=data))

    async def run_lifespan() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client,
        ):
            r = await client.get(S, headers=headers(server))
            assert r.status_code == 200

    try:
        asyncio.run(run_lifespan())
        rows = store._db.execute(
            "SELECT session_id, what FROM read_audit ORDER BY id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [(SID, "manifest")]
    finally:
        store.close()
