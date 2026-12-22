# vim: filetype=python
"""Start the real server script and use it over a socket."""

import os
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from search import SEARCH_FILE, Owner, SearchIndex
from store import Store

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _run(data: Path, output: list[str]) -> Iterator[tuple[str, str]]:
    """Start the server script on `data`. Yield its URL and its metrics URL;
    at the end, put its output in `output`."""
    port = _free_port()
    metrics_port = _free_port()
    env = {
        **os.environ,
        "HYPERSPACE_DATA_DIR": str(data),
        "HYPERSPACE_PORT": str(port),
        "HYPERSPACE_METRICS_PORT": str(metrics_port),
        # No model download in the tests.
        "HYPERSPACE_EMBEDDER": "hash",
    }
    proc = subprocess.Popen(
        ["uv", "run", "-qs", str(ROOT / "server/hyperspace-server.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 120
        while True:
            if proc.poll() is not None:
                out = proc.stdout.read().decode() if proc.stdout else ""
                pytest.fail(f"server exited: {out}")
            try:
                if httpx.get(f"{url}/healthz", timeout=1).text == "ok":
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                pytest.fail("server did not start")
            time.sleep(0.2)
        yield url, f"http://127.0.0.1:{metrics_port}/metrics"
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        if proc.stdout:
            output.append(proc.stdout.read().decode())


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[str, Path, str]]:
    data = tmp_path / "data"
    with _run(data, []) as (url, metrics_url):
        yield url, data, metrics_url


@pytest.mark.slow
def test_server_script(server: tuple[str, Path, str]) -> None:
    url, data, metrics_url = server
    out = subprocess.run(
        [
            "uv",
            "run",
            "-qs",
            str(ROOT / "scripts/new-credential.py"),
            "--host",
            "laptop",
            "--read",
            "all",
            "--data-dir",
            str(data),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    token = out.stdout.strip()
    assert token.startswith("hsp_")
    assert oct((data / "accounts.toml").stat().st_mode & 0o777) == "0o600"
    r = httpx.get(f"{url}/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json()["host"] == "laptop"
    assert "server" not in {k.lower() for k in r.headers}

    credential_id = token.split("_")[1]
    subprocess.run(
        [
            "uv",
            "run",
            "-qs",
            str(ROOT / "scripts/revoke-credential.py"),
            credential_id,
            "--data-dir",
            str(data),
        ],
        check=True,
        capture_output=True,
    )
    r = httpx.get(f"{url}/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401

    # The metrics port serves the requests above, and the index warmer made
    # its first pass at startup.
    metrics = httpx.get(metrics_url).text
    assert (
        'hyperspace_http_request_duration_seconds_count{method="GET",'
        'route="/v1/whoami",status="401"} 1.0'
    ) in metrics
    assert "hyperspace_index_warm_duration_seconds_count 1.0" in metrics


@pytest.mark.slow
def test_startup_logs_its_steps_and_sweeps_after_the_listen(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = Store(data)
    # Search data of a generation that is not in the index.
    store.search_index().put_text(
        Owner("default", "claude-code", "s1"),
        "gen_purged",
        0,
        9,
        {
            "extractor": "x",
            "start": 0,
            "end": 9,
            "passages": [{"start": 0, "end": 9, "role": "agent", "text": "orphan"}],
        },
    )
    store.close()
    output: list[str] = []
    with _run(data, output):
        deadline = time.monotonic() + 30
        while SearchIndex(data / SEARCH_FILE).generations():
            assert time.monotonic() < deadline, "the sweep did not run"
            time.sleep(0.2)
    log = output[0]
    for step in (
        "python start and imports",
        "open the index",
        "recover the generation files",
        "open the search data",
        "all steps before listen",
    ):
        assert f"startup: {step}: " in log
    # The sweep is not a step before the listen.
    assert log.index("startup: all steps before listen: ") < log.index(
        "the sweep of the search data: "
    )
    assert "deleted the search data of 1 purged generations" in log
    # A graceful stop empties the WAL files, so that the next start does not
    # read them back.
    assert "checkpoint at shutdown: " in log and "not complete" not in log
    for name in ("index.sqlite3-wal", "search.sqlite3-wal"):
        wal = data / name
        assert not wal.exists() or wal.stat().st_size == 0
