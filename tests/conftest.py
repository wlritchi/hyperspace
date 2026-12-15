# vim: filetype=python
"""Pytest configuration: put lib/ and tests/ on the path, register markers,
and keep the tests away from the user's keyring, token cache, and Claude Code
session."""

import os
import sys
from pathlib import Path

import keyring.core
import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_LIB = _TESTS_DIR.parent / "lib"
# The Codex plugin is not installed in the test environment, so that the
# other tests see only the built-in harnesses. Its tests register it with
# `registry.use`.
_CODEX = _TESTS_DIR.parent / "harnesses" / "codex" / "src"
for _p in (str(_LIB), str(_TESTS_DIR), str(_CODEX)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _hs import MemoryCache, MemoryKeyring
from hyperspace_client import keycache

# For CLI subprocesses: a keyring that holds nothing.
os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "slow: end-to-end tests that start the server")


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> MemoryKeyring:
    fake = MemoryKeyring()
    monkeypatch.setattr(keyring.core, "_keyring_backend", fake)
    return fake


@pytest.fixture(autouse=True)
def no_claude_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests can run inside a Claude Code session, whose variables
    change the client's behavior."""
    for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_JOB_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_agy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the tests away from the user's agy conversations and tmux. A
    test of the agy driver sets its own data directory and binary."""
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "agy-data"))
    monkeypatch.setenv("HYPERSPACE_AGY", "hyperspace-test-no-agy")
    monkeypatch.setenv("HYPERSPACE_TMUX_SOCKET", f"hyperspace-test-{os.getpid()}")
    # The agy adapter writes its row logs in the client state directory.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))


@pytest.fixture(autouse=True)
def no_codex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the tests away from the user's Codex threads. The tests can run
    inside a Codex thread, whose variables name it."""
    for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("HYPERSPACE_CODEX_BIN", "hyperspace-test-no-codex")


@pytest.fixture(autouse=True)
def token_cache(monkeypatch: pytest.MonkeyPatch) -> MemoryCache:
    cache = MemoryCache()
    monkeypatch.setattr(keycache, "CACHE", cache)
    return cache
