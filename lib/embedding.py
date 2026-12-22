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
from dataclasses import dataclass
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


@dataclass(frozen=True)
class PinnedModel:
    """The files of a model that can load from a local directory
    (`HYPERSPACE_LOCAL_MODEL_DIR`): the Hugging Face repository and the
    revision that they come from, and the SHA-256 of each file. The paths
    are relative to the directory, as in the repository."""

    repo: str
    revision: str
    files: dict[str, str]


# By the name of the model in `fastembed`. Only these models load from a
# local directory. To add a model, pin each file that `fastembed` reads for
# it (`model_file`, `additional_files`, and the JSON files of the tokenizer and
# the model configuration), all from one revision.
PINNED_MODELS: dict[str, PinnedModel] = {
    "ibm-granite/granite-embedding-small-english-r2": PinnedModel(
        repo="onnx-community/granite-embedding-small-english-r2-ONNX",
        revision="1dc7835ba0cb9c76a3618d0bf0c427c97671b3c8",
        files={
            "config.json": (
                "1a1710c20911da8c96179716bf44058e54cca6fa7952cce77be83ef05edae3ee"
            ),
            "special_tokens_map.json": (
                "ea97ecdbcc73713039d8d64dbb05e3689495c96657fbd9a18f5bed381be81049"
            ),
            "tokenizer.json": (
                "feeb83348dcb033bc6b9d2e1f7906ca9eb2d122845000c9416d894d7c2927149"
            ),
            "tokenizer_config.json": (
                "ce06781b38bb393db68c9e0709bddd31ef5d88f2c6fbb3fd9f369778fb85e451"
            ),
            "onnx/model.onnx": (
                "cddb145cd1147ec24a3908b2ca2602b98b20a3d198365cff270b7cb26c98179e"
            ),
            "onnx/model.onnx_data": (
                "86a3a705d4598615894d89540ea71a3d9bbdb17a315e79edcd5dfc737222834b"
            ),
        },
    ),
}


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
    """The settings name a provider that does not exist, or a local model
    that has no pinned files."""


class ModelFilesError(Exception):
    """A file of a local model is missing or has a different hash."""


def make_embedder(
    spec: str, model_dir: Path, threads: int, local_dir: Path | None = None
) -> Embedder | None:
    """The provider of the setting `spec`, or None for `none`. Loading the
    model waits until the first use.

    With `local_dir`, a `fastembed` provider loads the files of its model
    from that directory and never downloads them. Other providers ignore
    `local_dir`.
    """
    kind, _, arg = spec.partition(":")
    if kind == "none":
        return None
    if kind == "hash":
        return HashEmbedder(int(arg) if arg else 256)
    if kind == "fastembed" and arg:
        if local_dir is None:
            default_hf_home(model_dir)
            return FastEmbedEmbedder(arg, model_dir, threads)
        pinned = PINNED_MODELS.get(arg)
        if pinned is None:
            raise EmbedderError(
                f"the model {arg!r} has no pinned files, so it cannot load from"
                f" a local directory; pinned models: {sorted(PINNED_MODELS)}"
            )
        # A second guard: the Hugging Face libraries do no network requests.
        # Set it before the server starts threads (see `default_hf_home`).
        os.environ["HF_HUB_OFFLINE"] = "1"
        return FastEmbedEmbedder(arg, model_dir, threads, local_dir, pinned)
    raise EmbedderError(f"unknown embedder {spec!r}")


def verify_model_files(directory: Path, pinned: PinnedModel) -> None:
    """Raise `ModelFilesError` if a pinned file is not in `directory` or has
    a different SHA-256. The error names each bad file."""
    problems: list[str] = []
    for name, expected in pinned.files.items():
        path = directory / name
        try:
            with path.open("rb") as f:
                actual = hashlib.file_digest(f, "sha256").hexdigest()
        except FileNotFoundError:
            problems.append(f"{name}: missing")
            continue
        except OSError as e:
            problems.append(f"{name}: {e.strerror}")
            continue
        if actual != expected:
            problems.append(f"{name}: sha256 {actual}, expected {expected}")
    if problems:
        raise ModelFilesError(
            f"the model files in {directory} are not correct: "
            + "; ".join(problems)
            + f". Get them from https://huggingface.co/{pinned.repo}"
            f" at revision {pinned.revision}"
        )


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
    """A local ONNX model through `fastembed`. Make it with `make_embedder`,
    which also sets the environment of the Hugging Face libraries.

    Without `local_dir`, the first use downloads the model into `model_dir`.
    With `local_dir`, the first use checks the files of `pinned` in
    `local_dir` and loads them; it never downloads.
    """

    def __init__(
        self,
        name: str,
        model_dir: Path,
        threads: int,
        local_dir: Path | None = None,
        pinned: PinnedModel | None = None,
    ) -> None:
        if (local_dir is None) != (pinned is None):
            raise ValueError("local_dir and pinned go together")
        self.name = name
        self.model_dir = model_dir
        self.threads = threads
        self.local_dir = local_dir
        self.pinned = pinned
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

                if self.local_dir is None or self.pinned is None:
                    self.model_dir.mkdir(parents=True, exist_ok=True)
                    self._model = TextEmbedding(
                        self.name, cache_dir=str(self.model_dir), threads=self.threads
                    )
                else:
                    verify_model_files(self.local_dir, self.pinned)
                    # `fastembed` requires a `cache_dir` and creates it if it
                    # is missing. Use `local_dir`, which exists, so that the
                    # library creates no directory.
                    self._model = TextEmbedding(
                        self.name,
                        cache_dir=str(self.local_dir),
                        threads=self.threads,
                        specific_model_path=str(self.local_dir),
                        local_files_only=True,
                    )
                    log.info("loaded the model %s from %s", self.name, self.local_dir)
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
