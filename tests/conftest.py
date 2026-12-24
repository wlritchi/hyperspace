# vim: filetype=python
"""Pytest configuration: put lib/ and tests/ on the path, register markers,
and keep the tests away from the user's keyring, token cache, client
configuration, and harness sessions."""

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

from _hs import MemoryCache, MemoryKeyring, trust_all
from hyperspace_client import keycache
from hyperspace_client.builtin.claude_code import trust as claude_trust_mod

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
def no_hyperspace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests can run in a session that `hyperspace launch` started, or in
    a shell that configures the client. Their `HYPERSPACE_*` variables change
    the client's behavior, for example the launch marker. A test that needs
    one of these variables sets it. The `HYPERSPACE_TEST_*` variables select
    optional tests, so they stay."""
    for name in list(os.environ):
        if name.startswith("HYPERSPACE_") and not name.startswith("HYPERSPACE_TEST_"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def no_claude_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests can run inside a Claude Code session, whose variables
    change the client's behavior."""
    for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_JOB_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_agy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, no_hyperspace_env: None
) -> None:
    """Keep the tests away from the user's agy conversations and tmux. A
    test of the agy driver sets its own data directory and binary. The
    fixture depends on `no_hyperspace_env`, so that it sets its variables
    after that fixture deletes them."""
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "agy-data"))
    monkeypatch.setenv("HYPERSPACE_AGY", "hyperspace-test-no-agy")
    monkeypatch.setenv("HYPERSPACE_TMUX_SOCKET", f"hyperspace-test-{os.getpid()}")
    # The agy adapter writes its row logs in the client state directory.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))


@pytest.fixture(autouse=True)
def no_codex(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, no_hyperspace_env: None
) -> None:
    """Keep the tests away from the user's Codex threads. The tests can run
    inside a Codex thread, whose variables name it. The fixture depends on
    `no_hyperspace_env` for the same reason as `no_agy`."""
    for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("HYPERSPACE_CODEX_BIN", "hyperspace-test-no-codex")


@pytest.fixture(autouse=True)
def claude_trust(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Keep the tests away from the trust in the user's `~/.claude.json`.
    With no `CLAUDE_CONFIG_DIR`, the trust part of Claude Code uses a file
    that trusts each workspace, so that a launch in a test starts. A test of
    the trust writes its own file. Return the path of the file."""
    # Not in `tmp_path`: some tests list that directory.
    path = tmp_path_factory.mktemp("claude-home") / ".claude.json"
    trust_all(path)
    original = claude_trust_mod.config_file

    def config_file(env: dict[str, str] | None = None) -> Path:
        values = os.environ if env is None else env
        return original(env) if values.get("CLAUDE_CONFIG_DIR") else path

    monkeypatch.setattr(claude_trust_mod, "config_file", config_file)
    return path


@pytest.fixture(autouse=True)
def token_cache(monkeypatch: pytest.MonkeyPatch) -> MemoryCache:
    cache = MemoryCache()
    monkeypatch.setattr(keycache, "CACHE", cache)
    return cache
