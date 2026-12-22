# vim: filetype=python
"""The provider setting of `lib/embedding.py`."""

import hashlib
import os
import sys
import types
from pathlib import Path
from typing import ClassVar

import pytest

from app import Settings
from embedding import (
    DEFAULT_EMBEDDER,
    PINNED_MODELS,
    EmbedderError,
    FastEmbedEmbedder,
    HashEmbedder,
    ModelFilesError,
    PinnedModel,
    make_embedder,
    verify_model_files,
)


@pytest.fixture
def no_hf_home(monkeypatch: pytest.MonkeyPatch) -> None:
    # setenv first, so that the undo also removes a value that the test sets.
    monkeypatch.setenv("HF_HOME", "unset")
    monkeypatch.delenv("HF_HOME")


@pytest.mark.usefixtures("no_hf_home")
def test_fastembed_puts_hf_home_in_the_model_dir(tmp_path: Path) -> None:
    """The container's home is read-only, so the files of the Hugging Face
    libraries must go to the data volume."""
    embedder = make_embedder("fastembed:org/model", tmp_path / "models", 2)
    assert isinstance(embedder, FastEmbedEmbedder)
    assert embedder.model == "fastembed:org/model"
    assert os.environ["HF_HOME"] == str(tmp_path / "models" / "huggingface")


def test_fastembed_keeps_an_hf_home_that_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HF_HOME", str(tmp_path / "mine"))
    make_embedder("fastembed:org/model", tmp_path / "models", 2)
    assert os.environ["HF_HOME"] == str(tmp_path / "mine")


@pytest.mark.usefixtures("no_hf_home")
def test_other_providers_do_not_set_hf_home(tmp_path: Path) -> None:
    assert isinstance(make_embedder("hash:8", tmp_path, 2), HashEmbedder)
    assert make_embedder("none", tmp_path, 2) is None
    assert "HF_HOME" not in os.environ


# The local directory of model files (`HYPERSPACE_LOCAL_MODEL_DIR`).

PINS = PinnedModel(
    repo="org/model-ONNX",
    revision="0123abcd",
    files={
        "tokenizer.json": hashlib.sha256(b"tokens").hexdigest(),
        "onnx/model.onnx": hashlib.sha256(b"weights").hexdigest(),
    },
)


def _write_model(directory: Path, files: dict[str, bytes]) -> None:
    for name, content in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(content)


class FakeTextEmbedding:
    calls: ClassVar[list[tuple[str, dict[str, object]]]] = []

    def __init__(self, name: str, **kwargs: object) -> None:
        FakeTextEmbedding.calls.append((name, kwargs))


@pytest.fixture
def fake_fastembed(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, dict[str, object]]]:
    """A `fastembed` module that records how the provider makes the model.
    The tests do not install the real package."""
    module = types.ModuleType("fastembed")
    module.TextEmbedding = FakeTextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", module)
    FakeTextEmbedding.calls = []
    return FakeTextEmbedding.calls


@pytest.fixture
def hf_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HF_HOME", "HF_HUB_OFFLINE"):
        monkeypatch.setenv(name, "unset")
        monkeypatch.delenv(name)


def test_the_default_model_has_pinned_files() -> None:
    name = DEFAULT_EMBEDDER.removeprefix("fastembed:")
    pinned = PINNED_MODELS[name]
    files = set(pinned.files)
    assert {"tokenizer.json", "onnx/model.onnx", "onnx/model.onnx_data"} <= files
    assert all(len(digest) == 64 for digest in pinned.files.values())
    assert len(pinned.revision) == 40


@pytest.mark.usefixtures("hf_env")
def test_a_local_dir_sets_offline_and_not_hf_home(tmp_path: Path) -> None:
    embedder = make_embedder(DEFAULT_EMBEDDER, tmp_path / "models", 2, tmp_path)
    assert isinstance(embedder, FastEmbedEmbedder)
    assert embedder.model == DEFAULT_EMBEDDER
    assert embedder.local_dir == tmp_path
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert "HF_HOME" not in os.environ


@pytest.mark.usefixtures("hf_env")
def test_a_local_dir_refuses_a_model_without_pins(tmp_path: Path) -> None:
    with pytest.raises(EmbedderError, match="no pinned files"):
        make_embedder("fastembed:org/model", tmp_path / "models", 2, tmp_path)


@pytest.mark.usefixtures("hf_env")
def test_other_providers_ignore_a_local_dir(tmp_path: Path) -> None:
    assert isinstance(make_embedder("hash:8", tmp_path, 2, tmp_path), HashEmbedder)
    assert make_embedder("none", tmp_path, 2, tmp_path) is None
    assert "HF_HUB_OFFLINE" not in os.environ


def test_verify_accepts_matching_files(tmp_path: Path) -> None:
    _write_model(
        tmp_path,
        {"tokenizer.json": b"tokens", "onnx/model.onnx": b"weights", "README.md": b"x"},
    )
    verify_model_files(tmp_path, PINS)


def test_verify_names_each_missing_or_changed_file(tmp_path: Path) -> None:
    _write_model(tmp_path, {"tokenizer.json": b"other tokens"})
    with pytest.raises(ModelFilesError) as e:
        verify_model_files(tmp_path, PINS)
    message = str(e.value)
    assert "onnx/model.onnx: missing" in message
    digest = hashlib.sha256(b"other tokens").hexdigest()
    assert f"tokenizer.json: sha256 {digest}" in message
    assert "https://huggingface.co/org/model-ONNX at revision 0123abcd" in message


def test_local_load_checks_the_files_before_fastembed(
    tmp_path: Path, fake_fastembed: list[tuple[str, dict[str, object]]]
) -> None:
    embedder = FastEmbedEmbedder("org/model", tmp_path / "models", 2, tmp_path, PINS)
    _write_model(tmp_path, {"tokenizer.json": b"tokens", "onnx/model.onnx": b"bad"})
    with pytest.raises(ModelFilesError, match="onnx/model.onnx"):
        embedder._load()
    assert fake_fastembed == []

    # A later try, after the operator fixes the files, loads the model.
    _write_model(tmp_path, {"onnx/model.onnx": b"weights"})
    embedder._load()
    embedder._load()
    assert fake_fastembed == [
        (
            "org/model",
            {
                "cache_dir": str(tmp_path),
                "threads": 2,
                "specific_model_path": str(tmp_path),
                "local_files_only": True,
            },
        )
    ]
    assert not (tmp_path / "models").exists()


def test_settings_read_the_local_model_dir() -> None:
    assert Settings.from_env({}).local_model_dir is None
    settings = Settings.from_env({"HYPERSPACE_LOCAL_MODEL_DIR": "/models/granite"})
    assert settings.local_model_dir == Path("/models/granite")
