"""The registry of harness plugins. See "The registry" in the harness
plugins spec."""

import logging
import sys
import types
from collections.abc import Iterator, Mapping
from importlib.metadata import EntryPoint

import pytest

from hyperspace_client import registry
from hyperspace_client.builtin.agy import HARNESS as AGY
from hyperspace_client.builtin.claude_code import HARNESS as CLAUDE_CODE
from hyperspace_client.harness_api import (
    API_VERSION,
    Adapter,
    Current,
    Harness,
    HarnessContext,
    MissingPart,
    require,
)


def _files(hctx: HarnessContext) -> Adapter:
    raise NotImplementedError


def _harness(
    name: str, var: str = "", direct: bool = False, version: int = API_VERSION
) -> Harness:
    def current(env: Mapping[str, str]) -> Current | None:
        value = env.get(var) if var else None
        return Current(value, var, direct) if value else None

    return Harness(
        api_version=version,
        name=name,
        display_name=name.title(),
        files=_files,
        session_vars=(var,) if var else (),
        current_session=current,
    )


@pytest.fixture(autouse=True)
def fresh() -> Iterator[None]:
    registry.use(None)
    yield
    registry.use(None)


@pytest.fixture
def plugins(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """A module `fake_plugins` with harness objects, for entry points."""
    module = types.ModuleType("fake_plugins")
    monkeypatch.setitem(sys.modules, "fake_plugins", module)
    return module.__dict__


def _points(monkeypatch: pytest.MonkeyPatch, *points: tuple[str, str]) -> None:
    found = [EntryPoint(name, value, registry.GROUP) for name, value in points]

    def entry_points(group: str) -> list[EntryPoint]:
        assert group == registry.GROUP
        return found

    monkeypatch.setattr(registry.importlib.metadata, "entry_points", entry_points)
    registry.use(None)


def test_the_built_in_harnesses_load_through_their_entry_points() -> None:
    assert registry.names()[:2] == ["claude-code", "agy"]
    assert registry.get("claude-code") is CLAUDE_CODE
    assert registry.get("agy") is AGY
    assert registry.DEFAULT == "claude-code"


def test_other_harnesses_follow_in_name_order(
    monkeypatch: pytest.MonkeyPatch, plugins: dict[str, object]
) -> None:
    for name in ("zed", "codex", "agy", "claude-code"):
        plugins[name.replace("-", "_")] = _harness(name)
    _points(
        monkeypatch,
        *(
            (n, f"fake_plugins:{n.replace('-', '_')}")
            for n in ("zed", "codex", "agy", "claude-code")
        ),
    )
    assert registry.names() == ["claude-code", "agy", "codex", "zed"]
    assert [h.name for h in registry.harnesses()] == registry.names()


def test_a_name_of_two_distributions_is_not_used(
    monkeypatch: pytest.MonkeyPatch,
    plugins: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    plugins["a"] = _harness("agy")
    plugins["b"] = _harness("agy")
    _points(monkeypatch, ("agy", "fake_plugins:a"), ("agy", "fake_plugins:b"))
    with caplog.at_level(logging.WARNING, "hyperspace"):
        assert registry.names() == []
        assert registry.find("agy") is None
    assert "registered by more than one distribution" in caplog.text


@pytest.mark.parametrize(
    ("value", "logged"),
    [
        ("fake_plugins:missing", "AttributeError"),
        ("no_such_module:x", "ModuleNotFoundError"),
        ("fake_plugins:not_harness", "is not a Harness"),
        ("fake_plugins:old", "interface version 0"),
        ("fake_plugins:renamed", "gives the name other"),
    ],
)
def test_a_plugin_that_fails_to_load_is_skipped_and_logged_once(
    monkeypatch: pytest.MonkeyPatch,
    plugins: dict[str, object],
    caplog: pytest.LogCaptureFixture,
    value: str,
    logged: str,
) -> None:
    plugins["not_harness"] = object()
    plugins["old"] = _harness("x", version=0)
    plugins["renamed"] = _harness("other")
    plugins["good"] = _harness("good")
    _points(monkeypatch, ("x", value), ("good", "fake_plugins:good"))
    with caplog.at_level(logging.WARNING, "hyperspace"):
        assert registry.find("x") is None
        assert registry.find("x") is None
        assert [h.name for h in registry.harnesses()] == ["good"]
    assert caplog.text.count(logged) == 1
    with pytest.raises(registry.UnknownHarness):
        registry.get("x")


def test_find_loads_only_the_harness_it_needs(
    monkeypatch: pytest.MonkeyPatch, plugins: dict[str, object]
) -> None:
    plugins["good"] = _harness("good")
    _points(monkeypatch, ("good", "fake_plugins:good"), ("bad", "no_such_module:x"))
    assert registry.find("good") is not None
    assert "bad" not in registry._loaded  # pyright: ignore[reportPrivateUsage]


def test_the_current_session(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _harness("claude-code", "FIRST_ID")
    second = _harness("agy", "SECOND_ID")
    third = _harness("codex", "THIRD_ID", direct=True)
    registry.use({"claude-code": first, "agy": second, "codex": third})
    assert registry.current({}) is None
    found = registry.current({"SECOND_ID": "s"})
    assert found is not None and found[0] is second
    # Two results: the first in the order of the names.
    found = registry.current({"FIRST_ID": "f", "SECOND_ID": "s"})
    assert found is not None and found[0] is first
    assert found[1] == Current("f", "FIRST_ID")
    # The only direct result wins.
    found = registry.current({"FIRST_ID": "f", "THIRD_ID": "t"})
    assert found is not None and found[0] is third
    assert registry.session_vars() == ("FIRST_ID", "SECOND_ID", "THIRD_ID")


def test_a_missing_part_names_the_harness_and_the_part() -> None:
    harness = _harness("codex")
    with pytest.raises(MissingPart, match="harness codex has no restorer part"):
        require(harness, "restorer", harness.restorer)
