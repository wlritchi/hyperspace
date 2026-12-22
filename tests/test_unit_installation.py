"""The installation that the launcher compares to restart (see "A new client
version" in the session status spec)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hyperspace_client.launch_common import changes, installation


def dist(root: Path, name: str, version: str | None) -> None:
    folder = root / f"{name.replace('-', '_')}-{version or '0'}.dist-info"
    folder.mkdir(parents=True)
    meta = f"Metadata-Version: 2.1\nName: {name}\n"
    if version is not None:
        meta += f"Version: {version}\n"
    (folder / "METADATA").write_text(meta)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "site"
    root.mkdir()
    monkeypatch.setattr(sys, "path", [str(root)])
    return root


def test_a_new_distribution_changes_the_installation(site: Path) -> None:
    dist(site, "hyperspace-client", "1.0")
    assert installation() == {"hyperspace-client": "1.0"}
    # The same client version, with a new plugin.
    dist(site, "hyperspace-harness-codex", "1.0")
    assert installation() == {
        "hyperspace-client": "1.0",
        "hyperspace-harness-codex": "1.0",
    }


def test_no_installation_without_the_client(site: Path) -> None:
    dist(site, "httpx", "0.28.1")
    assert installation() is None


def test_incomplete_metadata_is_not_in_the_installation(site: Path) -> None:
    dist(site, "hyperspace-client", "1.0")
    dist(site, "half-installed", None)
    assert installation() == {"hyperspace-client": "1.0"}


def test_the_first_distribution_on_the_path_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    dist(first, "hyperspace_client", "1.1")
    dist(second, "hyperspace-client", "1.0")
    monkeypatch.setattr(sys, "path", [str(first), str(second)])
    assert installation() == {"hyperspace-client": "1.1"}


def test_changes() -> None:
    old = {"hyperspace-client": "1.0", "httpx": "0.28.0", "gone": "2"}
    new = {"hyperspace-client": "1.0", "httpx": "0.28.1", "codex": "1.0"}
    assert changes(old, new) == (
        "codex 1.0 (new), gone 2 (removed), httpx 0.28.0 -> 0.28.1"
    )
