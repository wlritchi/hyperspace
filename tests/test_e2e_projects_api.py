# vim: filetype=python
"""The routes of projects, in-process through the Starlette test client:
`POST .../project`, `GET /root`, `PUT /root`, the project fields of the state
and the list, `project=`, the root entry of an open list, and the
permissions."""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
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
from store import Store

WS = "/home/user/project"


@dataclass
class Env:
    client: TestClient
    tokens: dict[str, str]

    def h(self, who: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.tokens[who]}",
            "Hyperspace-Workspace": WS,
        }


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    data = tmp_path / "data"
    data.mkdir()
    specs = {
        "laptop": ("laptop", {"append", "read"}, "all"),
        "agent": ("agent-1", {"append", "read"}, "own"),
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
    app = create_app(store, AccountSources(path), Settings(data_dir=data))
    with TestClient(app) as client:
        yield Env(client, tokens)
    store.close()


def make(env: Env, sid: str, who: str = "laptop", **meta: Any) -> None:
    r = env.client.post(
        f"/v1/sessions/claude-code/{sid}/meta",
        headers=env.h(who),
        json={"title": f"title {sid}", **meta},
    )
    assert r.status_code == 200, r.text


def move(env: Env, sid: str, project: str, who: str = "laptop", base: int = 0) -> Any:
    return env.client.post(
        f"/v1/sessions/claude-code/{sid}/project",
        headers=env.h(who),
        json={"project": project, "source_kind": "user", "base_seq": base},
    )


def state(env: Env, sid: str, who: str = "laptop") -> Any:
    r = env.client.get(f"/v1/sessions/claude-code/{sid}/state", headers=env.h(who))
    assert r.status_code == 200, r.text
    return r.json()


def put_root(env: Env, sid: str, who: str = "laptop", base: int = 0) -> Any:
    return env.client.put(
        "/v1/root",
        headers=env.h(who),
        json={"session_id": sid, "source_kind": "user", "base_seq": base},
    )


def test_a_move_and_its_errors(env: Env) -> None:
    for sid in ("p", "q", "s"):
        make(env, sid)
    r = move(env, "s", "p")
    assert r.status_code == 200 and r.json()["project"]["project"] == "p"
    body = state(env, "s")
    assert body["project"]["seq"] == 1
    assert body["shown_under"]["session_id"] == "p"
    stale = move(env, "s", "q", base=0)
    assert stale.status_code == 409
    assert stale.json()["error"] == "stale_project"
    assert stale.json()["project"]["project"] == "p"
    cycle = move(env, "p", "s")
    assert (cycle.status_code, cycle.json()["error"]) == (409, "cycle")
    assert move(env, "s", "no-such", base=1).status_code == 404
    assert move(env, "s", "a b", base=1).status_code == 400
    assert move(env, "s", "p", who="reader").status_code == 403


def test_a_move_needs_read_access_to_both_sessions(env: Env) -> None:
    make(env, "mine", who="agent")
    make(env, "theirs")
    # The agent cannot read `theirs`: neither as the session nor as the
    # project.
    assert move(env, "theirs", "mine", who="agent").status_code == 404
    assert move(env, "mine", "theirs", who="agent").status_code == 404
    assert move(env, "mine", "root", who="agent").status_code == 200


def test_the_root_routes(env: Env) -> None:
    make(env, "r1")
    make(env, "r2")
    r = env.client.get("/v1/root", headers=env.h("reader"))
    assert r.status_code == 200 and r.json() == {"root": None, "seq": 0}
    assert put_root(env, "r1", who="agent").status_code == 403
    assert put_root(env, "r1", who="reader").status_code == 403
    r = put_root(env, "r1")
    assert r.status_code == 200 and r.json()["root"]["session_id"] == "r1"
    stale = put_root(env, "r2", base=0)
    assert stale.status_code == 409 and stale.json()["error"] == "stale_root"
    assert stale.json()["root"]["session_id"] == "r1"
    assert put_root(env, "root", base=1).status_code == 400
    root_move = move(env, "r1", "r2")
    assert (root_move.status_code, root_move.json()["error"]) == (409, "root")
    assert put_root(env, "r2", base=1).status_code == 200
    assert state(env, "r1")["shown_under"]["session_id"] == "r2"


def test_the_list_gives_the_fields_the_filter_and_the_root(env: Env) -> None:
    make(env, "r")
    make(env, "p")
    make(env, "s", links={"origin": "p"})
    put_root(env, "r")
    env.client.post(
        "/v1/sessions/claude-code/r/status",
        headers=env.h("laptop"),
        json={"status": "done", "source_kind": "user", "explicit": True, "base_seq": 0},
    )
    r = env.client.get("/v1/sessions?open=1&project=p", headers=env.h("laptop"))
    body = r.json()
    assert [s["session_id"] for s in body["sessions"]] == ["s"]
    assert body["sessions"][0]["state"]["shown_under"]["session_id"] == "p"
    # The root entry comes with the first page of an open list, also when
    # the root session is done and the filter does not match it.
    assert body["root"]["session_id"] == "r"
    assert body["root"]["state"]["status"]["status"] == "done"
    page = env.client.get("/v1/sessions?limit=1", headers=env.h("laptop")).json()
    assert "root" not in page
    assert "project" in page["sessions"][0]["state"]
    second = env.client.get(
        f"/v1/sessions?open=1&limit=1&cursor={page['next']}", headers=env.h("laptop")
    ).json()
    assert "root" not in second
    # The agent cannot read the root session.
    agent = env.client.get("/v1/sessions?open=1", headers=env.h("agent")).json()
    assert "root" not in agent
    bad = env.client.get("/v1/sessions?project=a%20b", headers=env.h("laptop"))
    assert bad.status_code == 400
