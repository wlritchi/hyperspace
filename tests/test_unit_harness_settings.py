"""The settings of the harnesses: the tables `[harness.<name>]` of
config.toml, the variables `HYPERSPACE_<NAME>_<SETTING>`, and the names from
before the tables. See "Settings" in the harness plugins spec."""

from pathlib import Path
from typing import Any

import pytest

from hyperspace_client import registry
from hyperspace_client.config import Config, ConfigError, env_name, load


def settings(cfg: Config, name: str) -> dict[str, Any]:
    return cfg.harness_settings(registry.get(name))


def test_variable_names() -> None:
    assert env_name("claude-code", "bin") == "HYPERSPACE_CLAUDE_CODE_BIN"
    assert env_name("agy", "idle_stop_minutes") == "HYPERSPACE_AGY_IDLE_STOP_MINUTES"


def test_the_defaults(tmp_path: Path) -> None:
    cfg = load({}, tmp_path / "none.toml")
    assert settings(cfg, "claude-code") == {
        "bin": "claude",
        "args": [],
        "idle_stop_minutes": 65,
    }
    assert settings(cfg, "agy") == {
        "bin": "agy",
        "args": [],
        "idle_stop_minutes": 10,
        "plugin": True,
    }


def test_a_table(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text(
        '[harness.claude-code]\nbin = "/opt/claude"\nargs = ["--agent", "a"]\n'
        "[harness.agy]\nidle_stop_minutes = 3\nplugin = false\n"
    )
    cfg = load({}, toml)
    assert settings(cfg, "claude-code")["bin"] == "/opt/claude"
    assert settings(cfg, "claude-code")["args"] == ["--agent", "a"]
    assert settings(cfg, "agy")["idle_stop_minutes"] == 3
    assert settings(cfg, "agy")["plugin"] is False


def test_the_table_wins_over_a_name_of_before(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text('claude_bin = "old"\n[harness.claude-code]\nbin = "new"\n')
    assert settings(load({}, toml), "claude-code")["bin"] == "new"
    assert "harness.claude-code.bin and claude_bin" in caplog.text


def test_a_variable_wins_over_the_table(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text('[harness.claude-code]\nbin = "table"\n')
    env = {"HYPERSPACE_CLAUDE_CODE_BIN": "own", "HYPERSPACE_CLAUDE": "old"}
    assert settings(load(env, toml), "claude-code")["bin"] == "own"
    env = {"HYPERSPACE_CLAUDE": "old"}
    assert settings(load(env, toml), "claude-code")["bin"] == "old"
    env = {"HYPERSPACE_CLAUDE_CODE_ARGS": '["--agent", "b"]'}
    assert settings(load(env, toml), "claude-code")["args"] == ["--agent", "b"]


def test_a_value_that_is_not_valid(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text('[harness.claude-code]\nargs = ["--resume"]\n')
    cfg = load({}, toml)
    # The value of a harness stops only a command that uses the harness.
    assert settings(cfg, "agy")["bin"] == "agy"
    with pytest.raises(ConfigError, match="harness.claude-code.args cannot contain"):
        settings(cfg, "claude-code")
    toml.write_text("[harness.agy]\nplugin = 1\n")
    with pytest.raises(ConfigError, match="harness.agy.plugin must be true or false"):
        settings(load({}, toml), "agy")


def test_a_key_that_is_not_a_setting(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text("[harness.agy]\nbinary = 1\n")
    with pytest.raises(ConfigError, match="harness.agy.binary is not a setting"):
        settings(load({}, toml), "agy")
    toml.write_text('harness = "agy"\n')
    with pytest.raises(ConfigError, match="harness must be a table"):
        load({}, toml)


def test_a_table_of_a_harness_that_is_not_installed(tmp_path: Path) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text('[harness.other]\nbin = "x"\n')
    assert load({}, toml).harness_tables == {"other": {"bin": "x"}}
