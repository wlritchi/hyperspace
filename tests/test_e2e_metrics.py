# vim: filetype=python
"""Prometheus metrics: request durations by route template, store waits and
writer holds, and the metrics endpoint on its own port."""

from __future__ import annotations

import logging
import socket
from pathlib import Path

import httpx
import pytest
from prometheus_client import generate_latest

from _hs import make_server
from app import Settings
from metrics import Metrics

SID = "6f0c7c43-1d8e-4c55-9b0f-1ab5f2d6c3a1"
WS = "/home/user/project"


def sample(metrics: Metrics, name: str, labels: dict[str, str]) -> float:
    value = metrics.registry.get_sample_value(name, labels)
    return 0.0 if value is None else value


def test_requests_have_the_route_template_and_status(tmp_path: Path) -> None:
    server = make_server(tmp_path / "data")
    client = server.api("laptop")._client
    try:
        response = client.post(
            f"/sessions/claude-code/{SID}/meta",
            headers={"Hyperspace-Workspace": WS},
            json={"title": "x"},
        )
        assert response.status_code == 200
        assert client.get(f"/sessions/claude-code/{SID}/state").status_code == 200
        assert client.get("/sessions?open=1&limit=5").status_code == 200
        assert client.get(f"/no/such/{SID}").status_code == 404
        assert client.request("PATCH", "/sessions").status_code == 405
    finally:
        server.close()

    m = server.metrics
    count = "hyperspace_http_request_duration_seconds_count"
    route = "/v1/sessions/{harness}/{sid}"
    assert (
        sample(m, count, {"method": "POST", "route": f"{route}/meta", "status": "200"})
        == 1
    )
    assert (
        sample(m, count, {"method": "GET", "route": f"{route}/state", "status": "200"})
        == 1
    )
    assert (
        sample(m, count, {"method": "GET", "route": "/v1/sessions", "status": "200"})
        == 1
    )
    assert (
        sample(m, count, {"method": "GET", "route": "unmatched", "status": "404"}) == 1
    )
    assert (
        sample(m, count, {"method": "other", "route": "/v1/sessions", "status": "405"})
        == 1
    )
    text = generate_latest(m.registry).decode()
    # No label has a session id or a query value.
    assert SID not in text
    assert "limit=5" not in text
    assert sample(m, "hyperspace_http_requests_in_progress", {}) == 0
    # Each request adds one observation of each wait.
    assert (
        sample(m, "hyperspace_store_wait_seconds_count", {"connection": "writer"}) == 5
    )
    assert sample(m, "hyperspace_store_writer_hold_seconds_count", {}) >= 1


def test_the_slow_request_log_has_the_parameter_names_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(tmp_path / "data", slow_request_seconds=-1)
    caplog.set_level(logging.INFO, logger="hyperspace")
    client = server.api("laptop")._client
    try:
        response = client.get(
            "/sessions",
            params={
                "lease_host": "secret-host",
                "open": "1",
                "limit": "7",
                "BAD\n": "x",
            },
        )
        assert response.status_code == 200
    finally:
        server.close()
    slow = [
        r.getMessage() for r in caplog.records if "slow request GET" in r.getMessage()
    ]
    assert len(slow) == 1
    assert " params=?,lease_host,limit,open " in slow[0]
    assert "secret-host" not in slow[0]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_the_metrics_endpoint_serves_the_registry(tmp_path: Path) -> None:
    server = make_server(tmp_path / "data")
    port = _free_port()
    http, thread = server.metrics.serve("127.0.0.1", port)
    try:
        assert server.api("laptop")._client.get("/whoami").status_code == 200
        response = httpx.get(f"http://127.0.0.1:{port}/metrics")
        assert response.status_code == 200
        assert (
            'hyperspace_http_request_duration_seconds_bucket{le="0.005",method="GET",'
            'route="/v1/whoami",status="200"}' in response.text
        )
        assert "process_resident_memory_bytes" in response.text
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        server.close()


def test_the_metrics_settings_come_from_the_environment() -> None:
    default = Settings.from_env({})
    assert default.metrics_port is None
    assert default.index_warm_seconds == 30
    settings = Settings.from_env(
        {
            "HYPERSPACE_METRICS_PORT": "9139",
            "HYPERSPACE_METRICS_HOST": "0.0.0.0",
            "HYPERSPACE_INDEX_WARM_SECONDS": "0",
        }
    )
    assert settings.metrics_port == 9139
    assert settings.metrics_host == "0.0.0.0"
    assert settings.index_warm_seconds == 0
