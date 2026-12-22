#!/usr/bin/env -S uv run -qs
# vim: filetype=python
"""The Hyperspace server.

    uv run -qs server/hyperspace-server.py

Configuration is in environment variables; see "Configuration" in the spec.
"""

# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "starlette>=0.47",
#     "uvicorn>=0.35",
#     "zstandard>=0.23",
#     "prometheus-client>=0.21",
#     "numpy>=2",
#     "fastembed>=0.10",
#     "hyperspace-protocol",
# ]
#
# [tool.uv.sources]
# hyperspace-protocol = { path = "../protocol" }
# ///

import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import uvicorn

from accounts import AccountSources
from app import Settings, create_app
from embedding import EmbedWorker, make_embedder
from finder import Finder
from metrics import Metrics
from startup import StartupLog, start_search_sweep
from store import Store
from vectors import MemoryVectorIndex
from warm import IndexWarmer


def main() -> None:
    # Data files hold transcripts: no access for other users.
    os.umask(0o027)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log = logging.getLogger("hyperspace")
    startup = StartupLog(log)
    settings = Settings.from_env()
    metrics = Metrics()
    with startup.step("open the index"):
        store = Store(
            settings.data_dir,
            read_connections=settings.read_connections,
            read_cache_bytes=settings.read_cache_bytes,
            on_writer_hold=metrics.writer_hold_seconds.observe,
        )
    with startup.step("recover the generation files"):
        cut = store.recover()
    if cut:
        log.warning("cut uncommitted frames from %d generation files", len(cut))
    with startup.step("read the accounts"):
        accounts = AccountSources(
            settings.data_dir / "accounts.toml", settings.accounts_dir
        )
    with startup.step("open the search data"):
        index = store.search_index()
    assert settings.model_dir is not None
    with startup.step("make the embedder"):
        embedder = make_embedder(
            settings.embedder,
            settings.model_dir,
            settings.embed_threads,
            settings.local_model_dir,
        )
    finder = Finder(store, index)
    if embedder is not None:
        # The process never stops the worker: it is a daemon thread.
        worker = EmbedWorker(index, embedder)
        worker.start()
        model = embedder.model
        finder = Finder(
            store,
            index,
            embedder,
            MemoryVectorIndex(index, model),
            # Vectors of an earlier run can rank before the first pass.
            lambda: worker.ready.is_set() or index.has_vectors(model),
        )
    with startup.step("make the app"):
        app = create_app(store, accounts, settings, metrics, finder)
    if settings.index_warm_seconds > 0:
        # The process never closes the warmer: see `IndexWarmer`.
        IndexWarmer(
            store.index_path,
            settings.index_warm_seconds,
            on_pass=metrics.observe_warm,
            slow_seconds=settings.slow_request_seconds,
        ).start()
    if settings.metrics_port is not None:
        metrics.serve(settings.metrics_host, settings.metrics_port)
    startup.done()
    # It does not delay the listen: see `start_search_sweep`.
    start_search_sweep(store, log)
    uvicorn.run(
        app,
        host=settings.listen_host,
        port=settings.port,
        # The app reads X-Forwarded-For itself, only from trusted proxies.
        proxy_headers=False,
        server_header=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
