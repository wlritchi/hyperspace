"""Embedding providers and the embed worker (see "Embedding provider" and
"Embed worker" in the transcript search spec).

A provider gives unit-norm float32 numpy vectors, so that a dot product is
the cosine similarity. The setting `HYPERSPACE_EMBEDDER` selects one
(`make_embedder`).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import numpy.typing as npt

from search import SearchIndex

log = logging.getLogger(__name__)

type Vectors = npt.NDArray[np.float32]

DEFAULT_EMBEDDER = "fastembed:ibm-granite/granite-embedding-small-english-r2"
# A passage longer than this gives more than one chunk.
EMBED_WINDOW = 2000
EMBED_OVERLAP = 200
# The passages that the worker embeds in one pass.
EMBED_BATCH = 64


class Embedder(Protocol):
    # A stable id of the model, recorded with each vector. Vectors of
    # different models are never compared.
    @property
    def model(self) -> str: ...

    def embed_documents(self, texts: Sequence[str]) -> Vectors:
        """One row for each text."""
        ...

    def embed_query(self, text: str) -> Vectors:
        """One row."""
        ...


class EmbedderError(Exception):
    """A setting names a provider that does not exist."""


def make_embedder(spec: str, model_dir: Path, threads: int) -> Embedder | None:
    """The provider of the setting `spec`, or None for `none`. Loading the
    model waits until the first use."""
    kind, _, arg = spec.partition(":")
    if kind == "none":
        return None
    if kind == "hash":
        return HashEmbedder(int(arg) if arg else 256)
    if kind == "fastembed" and arg:
        default_hf_home(model_dir)
        return FastEmbedEmbedder(arg, model_dir, threads)
    raise EmbedderError(f"unknown embedder {spec!r}")


def default_hf_home(model_dir: Path) -> None:
    """Put the files of `huggingface_hub` and `hf_xet` in `model_dir`,
    unless `HF_HOME` is set.

    `cache_dir` moves only the models. A Xet download also writes logs and
    staging files in `HF_HOME` (default `~/.cache/huggingface`), and the
    chart makes the root file system of the server read-only. Call this
    before the server starts threads: a change to the environment is not
    thread-safe.
    """
    os.environ.setdefault("HF_HOME", str(model_dir / "huggingface"))


def _normalize(vectors: Vectors) -> Vectors:
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1
    return (vectors / norms).astype(np.float32)


class HashEmbedder:
    """A deterministic bag of words, for tests: texts that share words get
    similar vectors. It needs no model."""

    _WORD = re.compile(r"\w+")

    def __init__(self, dimensions: int) -> None:
        self.dimensions = dimensions

    @property
    def model(self) -> str:
        return f"hash:{self.dimensions}"

    def embed_documents(self, texts: Sequence[str]) -> Vectors:
        out = np.zeros((len(texts), self.dimensions), dtype=np.float32)
        for i, text in enumerate(texts):
            for word in self._WORD.findall(text.lower()):
                digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
                out[i, int.from_bytes(digest) % self.dimensions] += 1
        return _normalize(out)

    def embed_query(self, text: str) -> Vectors:
        return self.embed_documents([text])


class FastEmbedEmbedder:
    """A local ONNX model through `fastembed`. The first use downloads the
    model into `model_dir`. Make it with `make_embedder`, which also sets
    `HF_HOME`."""

    def __init__(self, name: str, model_dir: Path, threads: int) -> None:
        self.name = name
        self.model_dir = model_dir
        self.threads = threads
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        return f"fastembed:{self.name}"

    def _load(self) -> Any:
        with self._lock:
            if self._model is None:
                # Only this provider needs the package and ONNX Runtime.
                from fastembed import TextEmbedding

                self.model_dir.mkdir(parents=True, exist_ok=True)
                self._model = TextEmbedding(
                    self.name, cache_dir=str(self.model_dir), threads=self.threads
                )
            return self._model

    def embed_documents(self, texts: Sequence[str]) -> Vectors:
        model = self._load()
        rows = list(model.embed(list(texts), batch_size=16))
        return _normalize(np.asarray(rows, dtype=np.float32))

    def embed_query(self, text: str) -> Vectors:
        model = self._load()
        rows = list(model.query_embed([text]))
        return _normalize(np.asarray(rows, dtype=np.float32))


def chunks(text: str) -> list[str]:
    """The chunks of a passage: windows of `EMBED_WINDOW` characters that
    overlap by `EMBED_OVERLAP` characters."""
    out: list[str] = []
    start = 0
    while True:
        out.append(text[start : start + EMBED_WINDOW])
        if start + EMBED_WINDOW >= len(text):
            return out
        start += EMBED_WINDOW - EMBED_OVERLAP


class EmbedWorker(threading.Thread):
    """Makes the vectors of new passages, in the background (see "Embed
    worker" in the spec). `ready` is set after the first pass that had no
    error."""

    def __init__(
        self,
        index: SearchIndex,
        embedder: Embedder,
        idle_seconds: float = 5.0,
        error_seconds: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(name="hyperspace-embed-worker", daemon=True)
        self.index = index
        self.embedder = embedder
        self.idle_seconds = idle_seconds
        self.error_seconds = error_seconds
        self._sleep = sleep
        self.ready = threading.Event()

    def run(self) -> None:
        while True:
            try:
                count = self.step()
            except Exception:
                log.exception("the embed worker failed; it tries again later")
                self._sleep(self.error_seconds)
                continue
            self.ready.set()
            if not count:
                self._sleep(self.idle_seconds)

    def step(self) -> int:
        """Embed the next batch of passages. Return the number of
        passages."""
        passages = self.index.unembedded(self.embedder.model, EMBED_BATCH)
        if not passages:
            return 0
        keys: list[tuple[int, int]] = []
        texts: list[str] = []
        for p in passages:
            for i, chunk in enumerate(chunks(p.text)):
                keys.append((p.id, i))
                texts.append(chunk)
        vectors = self.embedder.embed_documents(texts)
        rows = [
            (passage, chunk, vectors[n].astype("<f4").tobytes())
            for n, (passage, chunk) in enumerate(keys)
        ]
        self.index.put_vectors(self.embedder.model, rows, passages[-1].id)
        return len(passages)
