"""Prometheus metrics of the server.

The server serves them on a separate port (`HYPERSPACE_METRICS_PORT`), so that
the ingress of the API does not expose them. The labels have a bounded set of
values: a route is the template of the matched route (for example
`/v1/sessions/{harness}/{sid}/state`), never the path of the request.
"""

from __future__ import annotations

import threading
from wsgiref.simple_server import WSGIServer

from prometheus_client import (
    PLATFORM_COLLECTOR,
    PROCESS_COLLECTOR,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    start_http_server,
)

# The route label of a request that matched no route.
UNMATCHED_ROUTE = "unmatched"

# From 5 ms to 2 min. A list over slow storage can take many seconds, and the
# client waits up to 120 s for a list.
REQUEST_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    20.0,
    60.0,
    120.0,
)


class Metrics:
    """The metrics of one server, in their own registry."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.registry.register(PROCESS_COLLECTOR)
        self.registry.register(PLATFORM_COLLECTOR)
        self.request_seconds = Histogram(
            "hyperspace_http_request_duration_seconds",
            "Time from the start of a request to the end of its response.",
            ["method", "route", "status"],
            buckets=REQUEST_BUCKETS,
            registry=self.registry,
        )
        self.requests_in_progress = Gauge(
            "hyperspace_http_requests_in_progress",
            "Requests that started and did not end.",
            registry=self.registry,
        )
        self.store_wait_seconds = Histogram(
            "hyperspace_store_wait_seconds",
            "Time that one request waited for the writer connection or for a "
            "read connection of the index.",
            ["connection"],
            buckets=REQUEST_BUCKETS,
            registry=self.registry,
        )
        self.writer_hold_seconds = Histogram(
            "hyperspace_store_writer_hold_seconds",
            "Time that one write transaction held the writer connection, "
            "with its commit.",
            buckets=REQUEST_BUCKETS,
            registry=self.registry,
        )
        self.warm_seconds = Histogram(
            "hyperspace_index_warm_duration_seconds",
            "Time of one pass that reads the index files to keep them in the "
            "page cache. A long pass read pages from storage.",
            buckets=REQUEST_BUCKETS,
            registry=self.registry,
        )
        self.warm_bytes = Counter(
            "hyperspace_index_warm_read_bytes",
            "Bytes that the passes of the index warmer read.",
            registry=self.registry,
        )

    def observe_request(
        self,
        method: str,
        route: str,
        status: int,
        seconds: float,
        writer_wait: float,
        reader_wait: float,
    ) -> None:
        self.request_seconds.labels(method, route, str(status)).observe(seconds)
        self.store_wait_seconds.labels("writer").observe(writer_wait)
        self.store_wait_seconds.labels("reader").observe(reader_wait)

    def observe_warm(self, seconds: float, read_bytes: int) -> None:
        self.warm_seconds.observe(seconds)
        self.warm_bytes.inc(read_bytes)

    def serve(self, host: str, port: int) -> tuple[WSGIServer, threading.Thread]:
        """Serve the metrics over HTTP in a daemon thread."""
        return start_http_server(port, addr=host, registry=self.registry)
