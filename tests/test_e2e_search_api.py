# vim: filetype=python
"""Transcript search: the text routes and `GET /search`, in-process through
the Starlette test client (see the transcript search spec)."""

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import zstandard
from starlette.testclient import TestClient

from accounts import (
    Account,
    Accounts,
    AccountSources,
    Credential,
    dump_accounts,
    new_token,
)
from app import Settings, create_app
from embedding import EmbedWorker, HashEmbedder, chunks
from finder import Finder
from hyperspace_protocol import SNIPPET_END, SNIPPET_START
from store import SessionKey, Store
from vectors import MemoryVectorIndex

SID = "20e924a9-68b5-48d3-b1a4-15aa285980fd"
OTHER = "7d3c0f6e-1b2a-4c5d-8e9f-0a1b2c3d4e5f"
WS = "/home/wlritchi/hyperspace"
WS_AGENT = "/home/agent/workspace"


def s(sid: str) -> str:
    return f"/v1/sessions/claude-code/{sid}"


@dataclass
class Env:
    client: TestClient
    store: Store
    tokens: dict[str, str]
    worker: EmbedWorker

    def h(self, who: str, workspace: str | None = None, **extra: str) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.tokens[who]}", **extra}
        if workspace is not None:
            headers["Hyperspace-Workspace"] = workspace
        return headers


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    data = tmp_path / "data"
    data.mkdir()
    specs = {
        "laptop": ("laptop", {"append", "read", "grant"}, "all"),
        "agent": ("agent-1", {"append", "read", "grant"}, "granted"),
        "reader": ("reader", {"read"}, "all"),
    }
    tokens: dict[str, str] = {}
    creds: list[Credential] = []
    for name, (host, scopes, read) in specs.items():
        token, cid, digest = new_token()
        tokens[name] = token
        creds.append(
            Credential(
                id=cid,
                secret_sha256=digest,
                host=host,
                scopes=frozenset(scopes),
                read=read,
            )
        )
    path = data / "accounts.toml"
    path.write_text(
        dump_accounts(
            Accounts({"default": Account(id="default", credentials=tuple(creds))})
        )
    )
    store = Store(data)
    index = store.search_index()
    embedder = HashEmbedder(256)
    worker = EmbedWorker(index, embedder)
    finder = Finder(
        store,
        index,
        embedder,
        MemoryVectorIndex(index, embedder.model),
        worker.ready.is_set,
    )
    app = create_app(store, AccountSources(path), Settings(data_dir=data), None, finder)
    with TestClient(app) as client:
        yield Env(client, store, tokens, worker)
    store.close()


def log_session(env: Env, sid: str, lines: list[bytes], who: str = "laptop") -> str:
    """Make a session with one log, and return its generation."""
    ws = WS if who == "laptop" else WS_AGENT
    r = env.client.post(
        f"{s(sid)}/generations",
        headers=env.h(who, ws),
        json={"path": "transcript.jsonl", "cause": "root"},
    )
    assert r.status_code == 200, r.text
    gen = r.json()["id"]
    data = b"".join(lines)
    r = env.client.post(
        f"{s(sid)}/generations/{gen}/append",
        headers=env.h(
            who,
            ws,
            **{
                "Hyperspace-Base-Length": "0",
                "Hyperspace-Sha256": hashlib.sha256(data).hexdigest(),
            },
        ),
        content=data,
    )
    assert r.status_code == 200, r.text
    return gen


def upload(
    env: Env,
    sid: str,
    gen: str,
    body: dict[str, Any],
    who: str = "laptop",
    compress: bool = False,
) -> Any:
    raw = json.dumps(body).encode()
    headers = env.h(who)
    if compress:
        raw = zstandard.ZstdCompressor().compress(raw)
        headers["Content-Encoding"] = "zstd"
    return env.client.put(
        f"{s(sid)}/generations/{gen}/text", headers=headers, content=raw
    )


def passage(start: int, end: int, text: str, role: str = "agent") -> dict[str, Any]:
    return {"start": start, "end": end, "role": role, "text": text}


def search(env: Env, q: str, who: str = "laptop", **params: str) -> Any:
    r = env.client.get("/v1/search", headers=env.h(who), params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


def ids(body: Any) -> list[tuple[str, str]]:
    return [(r["session"]["session_id"], r["match"]) for r in body["results"]]


LINES = [b'{"n": 1}\n', b'{"n": 2}\n', b'{"n": 3}\n']


def test_coverage_rules(env: Env) -> None:
    gen = log_session(env, SID, LINES)
    r = env.client.get(f"{s(SID)}/text", headers=env.h("laptop"))
    assert r.json() == {
        "generations": {
            gen: {
                "path": "transcript.jsonl",
                "length": 27,
                "fork_offset": 0,
                "extractor": "",
                "end": 0,
            }
        }
    }
    r = upload(
        env,
        SID,
        gen,
        {
            "extractor": "test/1",
            "start": 0,
            "end": 18,
            "passages": [
                passage(0, 9, "first reply"),
                passage(9, 18, "a prompt", "user"),
            ],
        },
        compress=True,
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"extractor": "test/1", "end": 18}
    # A repeat changes nothing.
    r = upload(
        env, SID, gen, {"extractor": "test/1", "start": 0, "end": 9, "passages": []}
    )
    assert r.json() == {"extractor": "test/1", "end": 18}
    # A gap gives the coverage end.
    r = upload(
        env, SID, gen, {"extractor": "test/1", "start": 9, "end": 27, "passages": []}
    )
    assert r.status_code == 409
    assert r.json()["coverage"] == {"extractor": "test/1", "end": 18}
    # Past the end of the generation.
    r = upload(
        env, SID, gen, {"extractor": "test/1", "start": 18, "end": 28, "passages": []}
    )
    assert r.status_code == 400
    r = upload(
        env, SID, gen, {"extractor": "test/1", "start": 18, "end": 27, "passages": []}
    )
    assert r.json()["end"] == 27
    r = env.client.get(f"{s(SID)}/text", headers=env.h("laptop"))
    assert r.json() == {
        "generations": {
            gen: {
                "path": "transcript.jsonl",
                "length": 27,
                "fork_offset": 0,
                "extractor": "test/1",
                "end": 27,
            }
        }
    }
    assert ids(search(env, "first reply")) == [(SID, "text")]
    # A new extractor starts at the fork offset and replaces the passages.
    r = upload(
        env, SID, gen, {"extractor": "test/2", "start": 9, "end": 27, "passages": []}
    )
    assert r.status_code == 409 and r.json()["coverage"]["end"] == 0
    r = upload(
        env,
        SID,
        gen,
        {
            "extractor": "test/2",
            "start": 0,
            "end": 9,
            "passages": [passage(0, 9, "new")],
        },
    )
    assert r.json() == {"extractor": "test/2", "end": 9}
    assert search(env, "first reply")["results"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"extractor": "", "start": 0, "end": 9, "passages": []},
        {"extractor": "x", "start": 9, "end": 0, "passages": []},
        {"extractor": "x", "start": 0, "end": 9, "passages": [passage(0, 10, "x")]},
        {"extractor": "x", "start": 0, "end": 9, "passages": [passage(0, 9, " ")]},
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [passage(0, 9, "x", "bot")],
        },
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [passage(5, 9, "b"), passage(0, 5, "a")],
        },
    ],
)
def test_bad_uploads(env: Env, body: dict[str, Any]) -> None:
    gen = log_session(env, SID, LINES)
    assert upload(env, SID, gen, body).status_code == 400


def test_upload_needs_append_and_read(env: Env) -> None:
    gen = log_session(env, SID, LINES)
    body = {"extractor": "x", "start": 0, "end": 9, "passages": []}
    assert upload(env, SID, gen, body, who="reader").status_code == 403
    # The agent cannot read the session of the laptop: the same answer as a
    # session that does not exist.
    assert upload(env, SID, gen, body, who="agent").status_code == 404
    assert upload(env, OTHER, gen, body).status_code == 404


def test_search_order_and_access(env: Env) -> None:
    gen = log_session(env, SID, LINES)
    other = log_session(env, OTHER, LINES, who="agent")
    upload(
        env,
        SID,
        gen,
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [passage(0, 9, "the Lease moved")],
        },
    )
    upload(
        env,
        OTHER,
        other,
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [passage(0, 9, "no match")],
        },
        who="agent",
    )
    r = env.client.post(
        f"{s(OTHER)}/meta",
        headers=env.h("agent", WS_AGENT),
        json={"title": "Lease work"},
    )
    assert r.status_code == 200, r.text
    body = search(env, "lease")
    assert ids(body) == [(OTHER, "title"), (SID, "text")]
    assert body["semantic"] is False
    snippet = body["results"][1]["snippets"][0]
    assert snippet == {
        "role": "agent",
        "text": f"the {SNIPPET_START}Lease{SNIPPET_END} moved",
    }
    # The agent reads only its own session.
    assert ids(search(env, "lease", who="agent")) == [(OTHER, "title")]
    # Each session with a snippet gets an audit row.
    rows = env.store._db.execute(
        "SELECT session_id, what FROM read_audit WHERE what = 'search'"
    ).fetchall()
    assert [tuple(r) for r in rows] == [(SID, "search")]
    # Too short for the text index; the title filter still works.
    assert ids(search(env, "le")) == [(OTHER, "title")]
    assert ids(search(env, "lease", harness="agy")) == []


def test_note_and_text_filter(env: Env) -> None:
    log_session(env, SID, LINES)
    r = env.client.post(
        f"{s(SID)}/status",
        headers=env.h("laptop"),
        json={
            "status": "waiting",
            "wake": "message",
            "note": "Waiting for the PR review",
            "source_kind": "agent",
            "explicit": True,
            "base_seq": 0,
        },
    )
    assert r.status_code == 200, r.text
    assert ids(search(env, "pr review")) == [(SID, "note")]
    listed = env.client.get(
        "/v1/sessions", headers=env.h("laptop"), params={"text": "PR REVIEW"}
    ).json()
    assert [x["session_id"] for x in listed["sessions"]] == [SID]
    listed = env.client.get(
        "/v1/sessions", headers=env.h("laptop"), params={"text": "nothing"}
    ).json()
    assert listed["sessions"] == []


def test_purges_remove_text(env: Env) -> None:
    gen = log_session(env, SID, LINES)
    other = log_session(env, OTHER, LINES)
    for sid, g in ((SID, gen), (OTHER, other)):
        upload(
            env,
            sid,
            g,
            {
                "extractor": "x",
                "start": 0,
                "end": 9,
                "passages": [passage(0, 9, "secret token")],
            },
        )
    assert len(search(env, "secret")["results"]) == 2
    env.store.purge_session(SessionKey("default", "claude-code", SID), "test")
    assert ids(search(env, "secret")) == [(OTHER, "text")]
    env.store.purge_generation(
        SessionKey("default", "claude-code", OTHER), other, "test"
    )
    assert search(env, "secret")["results"] == []
    assert env.store.search_index().generations() == set()


def test_sweep_and_hidden_orphans(env: Env) -> None:
    gen = log_session(env, SID, LINES)
    upload(
        env,
        SID,
        gen,
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [passage(0, 9, "orphan text")],
        },
    )
    # A purge that stopped before it deleted the search data.
    index = env.store.search_index()
    env.store._search = None
    (env.store.data_dir / "search.sqlite3").rename(env.store.data_dir / "aside")
    env.store.purge_session(SessionKey("default", "claude-code", SID), "test")
    (env.store.data_dir / "aside").rename(env.store.data_dir / "search.sqlite3")
    env.store._search = index
    assert index.generations() == {gen}
    # The results go through the index.
    assert search(env, "orphan")["results"] == []
    assert env.store.sweep_search() == 1
    assert index.generations() == set()


def test_hybrid_search(env: Env) -> None:
    gen = log_session(env, SID, LINES)
    other = log_session(env, OTHER, LINES)
    upload(
        env,
        SID,
        gen,
        {
            "extractor": "x",
            "start": 0,
            "end": 18,
            "passages": [
                passage(0, 9, "the other host stole the lease of this session", "user"),
                passage(9, 18, "Bash: git status", "tool"),
            ],
        },
    )
    upload(
        env,
        OTHER,
        other,
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [passage(0, 9, "a recipe for bread")],
        },
    )
    # Before the worker made a pass, hybrid gives the text results.
    body = search(env, "lease stole", mode="hybrid")
    assert body == {"results": [], "semantic": False}
    while env.worker.step():
        pass
    env.worker.ready.set()
    body = search(env, "lease stole", mode="hybrid")
    assert body["semantic"] is True
    assert ids(body)[0] == (SID, "semantic")
    # Tool calls get no vectors.
    vectors = env.store.search_index().vectors("hash:256", "default", 0)
    assert len(vectors) == 2
    # A deletion reloads the vectors.
    env.store.purge_session(SessionKey("default", "claude-code", SID), "test")
    assert all(sid != SID for sid, _ in ids(search(env, "lease stole", mode="hybrid")))


def test_bad_search_requests(env: Env) -> None:
    for params in ({"q": ""}, {"q": "x" * 501}, {"q": "x", "mode": "fuzzy"}):
        r = env.client.get("/v1/search", headers=env.h("laptop"), params=params)
        assert r.status_code == 400


def test_chunks() -> None:
    assert chunks("short") == ["short"]
    text = "".join(chr(ord("a") + i % 26) for i in range(4100))
    parts = chunks(text)
    assert [len(p) for p in parts] == [2000, 2000, 500]
    assert parts[1].startswith(text[1800:1810])
    assert parts[-1].endswith(text[-10:])
