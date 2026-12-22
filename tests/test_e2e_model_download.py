# vim: filetype=python
"""The server gets the default embedding model in two ways:

- It downloads the model when it cannot write the default cache of the
  Hugging Face libraries, as in the container of the chart (a read-only root
  file system).
- It loads the pinned files of the model from `HYPERSPACE_LOCAL_MODEL_DIR`,
  and does not use Hugging Face.

The tests use the network and download about 190 MiB each, so they run only
when HYPERSPACE_TEST_MODEL_DOWNLOAD is set:

    HYPERSPACE_TEST_MODEL_DOWNLOAD=1 uv run -qs tests/run.py -k model_download
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from accounts import Account, Accounts, Credential, dump_accounts, new_token
from embedding import DEFAULT_EMBEDDER, PINNED_MODELS, verify_model_files
from search import SEARCH_FILE
from test_e2e_server import ROOT, _free_port

SID = "20e924a9-68b5-48d3-b1a4-15aa285980fd"
WS = "/home/wlritchi/hyperspace"

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        not os.environ.get("HYPERSPACE_TEST_MODEL_DOWNLOAD"),
        reason="downloads a model; set HYPERSPACE_TEST_MODEL_DOWNLOAD=1",
    ),
    # root can write a directory of mode 0555.
    pytest.mark.skipif(os.geteuid() == 0, reason="needs a user that is not root"),
]


def _server_env(tmp_path: Path, data: Path) -> dict[str, str]:
    """The environment of a server on `data`, whose default cache of the
    Hugging Face libraries is read-only."""
    # Without HF_HOME, huggingface_hub and hf_xet write in
    # $XDG_CACHE_HOME/huggingface. uv keeps its own cache.
    read_only = tmp_path / "cache-home"
    read_only.mkdir(mode=0o555)
    uv_cache = subprocess.run(
        ["uv", "cache", "dir"], check=True, capture_output=True, text=True
    ).stdout.strip()
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "HF_HOME",
            "HF_XET_CACHE",
            "HF_HUB_OFFLINE",
            "HYPERSPACE_EMBEDDER",
            "HYPERSPACE_MODEL_DIR",
            "HYPERSPACE_LOCAL_MODEL_DIR",
        }
    }
    return env | {
        "HYPERSPACE_DATA_DIR": str(data),
        "HYPERSPACE_PORT": str(_free_port()),
        "XDG_CACHE_HOME": str(read_only),
        "UV_CACHE_DIR": uv_cache,
    }


def _embed_and_search(tmp_path: Path, data: Path, env: dict[str, str]) -> None:
    """Start the server, send one passage, and wait until the embed worker
    gives it a vector of the default model. Then a hybrid search must find
    it by its meaning."""
    token, cid, digest = new_token()
    credential = Credential(
        id=cid,
        secret_sha256=digest,
        host="laptop",
        scopes=frozenset({"append", "read"}),
        read="all",
    )
    (data / "accounts.toml").write_text(
        dump_accounts(
            Accounts({"default": Account(id="default", credentials=(credential,))})
        )
    )
    log = (tmp_path / "server.log").open("wb")
    proc = subprocess.Popen(
        ["uv", "run", "-qs", str(ROOT / "server/hyperspace-server.py")],
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{env['HYPERSPACE_PORT']}"
    headers = {"Authorization": f"Bearer {token}", "Hyperspace-Workspace": WS}
    session = f"{url}/v1/sessions/claude-code/{SID}"
    try:
        deadline = time.monotonic() + 120
        while True:
            assert proc.poll() is None, (tmp_path / "server.log").read_text()
            try:
                if httpx.get(f"{url}/healthz", timeout=1).text == "ok":
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < deadline, "the server did not start"
            time.sleep(0.2)

        r = httpx.post(
            f"{session}/generations",
            headers=headers,
            json={"path": "transcript.jsonl", "cause": "root"},
        )
        assert r.status_code == 200, r.text
        gen = r.json()["id"]
        line = b'{"n": 1}\n'
        r = httpx.post(
            f"{session}/generations/{gen}/append",
            headers={
                **headers,
                "Hyperspace-Base-Length": "0",
                "Hyperspace-Sha256": hashlib.sha256(line).hexdigest(),
            },
            content=line,
        )
        assert r.status_code == 200, r.text
        text = "the other host stole the lease of this session"
        r = httpx.put(
            f"{session}/generations/{gen}/text",
            headers=headers,
            content=json.dumps(
                {
                    "extractor": "x",
                    "start": 0,
                    "end": len(line),
                    "passages": [
                        {"start": 0, "end": len(line), "role": "user", "text": text}
                    ],
                }
            ),
        )
        assert r.status_code == 200, r.text

        # The worker loads the model lazily, so wait for the first vector.
        db = sqlite3.connect(f"file:{data / SEARCH_FILE}?mode=ro", uri=True)
        deadline = time.monotonic() + 600
        while True:
            assert proc.poll() is None, (tmp_path / "server.log").read_text()
            (count,) = db.execute(
                "SELECT COUNT(*) FROM vectors WHERE model = ?",
                (DEFAULT_EMBEDDER,),
            ).fetchone()
            if count:
                break
            assert time.monotonic() < deadline, (tmp_path / "server.log").read_text()
            time.sleep(2)
        db.close()
        r = httpx.get(
            f"{url}/v1/search",
            headers=headers,
            params={"q": "which machine took over", "mode": "hybrid"},
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert r.json()["semantic"] is True
        assert [x["session"]["session_id"] for x in r.json()["results"]] == [SID]
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        log.close()


def test_model_download_without_a_writable_cache_home(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    env = _server_env(tmp_path, data)
    _embed_and_search(tmp_path, data, env)
    assert (data / "models" / "huggingface").is_dir()
    assert not any((tmp_path / "cache-home").iterdir())


def test_model_from_a_local_dir_without_hugging_face(tmp_path: Path) -> None:
    pinned = PINNED_MODELS[DEFAULT_EMBEDDER.removeprefix("fastembed:")]
    local = tmp_path / "granite"
    with httpx.Client(follow_redirects=True, timeout=120) as client:
        for name in pinned.files:
            path = local / name
            path.parent.mkdir(parents=True, exist_ok=True)
            url = (
                f"https://huggingface.co/{pinned.repo}/resolve/{pinned.revision}/{name}"
            )
            with client.stream("GET", url) as r, path.open("wb") as f:
                r.raise_for_status()
                for block in r.iter_bytes():
                    f.write(block)
    verify_model_files(local, pinned)
    # The server must not write in the directory of the model.
    for path in [local, *local.rglob("*")]:
        path.chmod(0o555 if path.is_dir() else 0o444)

    data = tmp_path / "data"
    data.mkdir()
    env = _server_env(tmp_path, data)
    # A request to Hugging Face fails.
    env |= {
        "HYPERSPACE_LOCAL_MODEL_DIR": str(local),
        "HF_ENDPOINT": "http://127.0.0.1:9",
    }
    try:
        _embed_and_search(tmp_path, data, env)
    finally:
        for path in [local, *local.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
    assert not (data / "models").exists()
    assert not any((tmp_path / "cache-home").iterdir())
    assert "loaded the model" in (tmp_path / "server.log").read_text()
