# vim: filetype=python
"""The provider setting of `lib/embedding.py`."""

import os
from pathlib import Path

import pytest

from embedding import FastEmbedEmbedder, HashEmbedder, make_embedder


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
