"""The trust of a workspace: the kit, the trust part of each harness, and
`hyperspace trust`. See the workspace trust spec."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from hyperspace_client import cli, registry
from hyperspace_client import trust as trust_mod
from hyperspace_client.builtin.agy.trust import AgyTrust
from hyperspace_client.builtin.claude_code.trust import ClaudeTrust
from hyperspace_client.harness_api import (
    linked_worktree_of,
    main_checkout,
    replace_file,
)
from hyperspace_harness_codex.trust import CodexTrust


def make_repo(root: Path) -> Path:
    """A main checkout at `root`, with only the files that `main_checkout`
    reads."""
    (root / ".git").mkdir(parents=True)
    return root


def add_worktree(main: Path, where: Path) -> Path:
    """A linked worktree of `main` at `where`, as `git worktree add` makes
    it."""
    gitdir = main / ".git" / "worktrees" / where.name
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n")
    (gitdir / "gitdir").write_text(f"{where / '.git'}\n")
    where.mkdir(parents=True)
    (where / ".git").write_text(f"gitdir: {gitdir}\n")
    return where


def test_main_checkout(tmp_path: Path) -> None:
    main = make_repo(tmp_path / "repo")
    (main / "sub").mkdir()
    tree = add_worktree(main, main / ".claude" / "worktrees" / "w")
    away = add_worktree(main, tmp_path / "away")
    assert main_checkout(str(main)) == str(main)
    assert main_checkout(str(main / "sub")) == str(main)
    assert main_checkout(str(tree)) == str(main)
    assert main_checkout(str(away)) == str(main)
    assert linked_worktree_of(str(away)) == str(main)
    assert linked_worktree_of(str(main)) is None
    (away / "sub").mkdir()
    assert linked_worktree_of(str(away / "sub")) is None
    assert main_checkout(str(tmp_path)) is None


def test_main_checkout_refuses_a_forged_worktree(tmp_path: Path) -> None:
    main = make_repo(tmp_path / "trusted")
    real = add_worktree(main, tmp_path / "real")
    # A downloaded directory whose own files claim the trusted repository.
    fake = tmp_path / "download"
    inside = fake / "meta"
    inside.mkdir(parents=True)
    (inside / "commondir").write_text(f"{main / '.git'}\n")
    (inside / "gitdir").write_text(f"{fake / '.git'}\n")
    (fake / ".git").write_text(f"gitdir: {inside}\n")
    assert main_checkout(str(fake)) is None
    assert linked_worktree_of(str(fake)) is None
    # A forged `.git` file that names the gitdir of a real worktree: the
    # main repository points back to the real worktree, not to this one.
    other = tmp_path / "other"
    other.mkdir()
    (other / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'real'}\n")
    assert linked_worktree_of(str(other)) is None
    # A link to the `.git` file of the real worktree.
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").symlink_to(real / ".git")
    assert main_checkout(str(linked)) is None
    assert linked_worktree_of(str(linked)) is None
    assert linked_worktree_of(str(real)) == str(main)


def test_main_checkout_of_bare_and_submodule(tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    (bare / "worktrees" / "w").mkdir(parents=True)
    (bare / "worktrees" / "w" / "commondir").write_text("../..\n")
    tree = tmp_path / "w"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {bare / 'worktrees' / 'w'}\n")
    assert main_checkout(str(tree)) is None
    # A submodule's gitdir has no commondir.
    main = make_repo(tmp_path / "repo")
    (main / ".git" / "modules" / "m").mkdir(parents=True)
    module = main / "m"
    module.mkdir()
    (module / ".git").write_text("gitdir: ../.git/modules/m\n")
    assert main_checkout(str(module)) is None
    assert linked_worktree_of(str(module)) is None


def test_replace_file(tmp_path: Path) -> None:
    tmp_path = tmp_path / "files"
    new = tmp_path / "d" / "new.json"
    replace_file(new, "{}")
    assert new.read_text() == "{}"
    assert stat.S_IMODE(new.stat().st_mode) == 0o600
    old = tmp_path / "old.json"
    old.write_text("x")
    old.chmod(0o640)
    link = tmp_path / "link.json"
    link.symlink_to(old)
    replace_file(link, "y")
    assert link.is_symlink() and old.read_text() == "y"
    assert stat.S_IMODE(old.stat().st_mode) == 0o640
    assert sorted(p.name for p in tmp_path.iterdir()) == ["d", "link.json", "old.json"]


def test_claude_trust(tmp_path: Path) -> None:
    path = tmp_path / "config" / ".claude.json"
    part = ClaudeTrust("hyperspace-test-no-claude", path)
    main = make_repo(tmp_path / "repo")
    away = add_worktree(main, tmp_path / "away")
    other = tmp_path / "other"
    other.mkdir()
    assert not part.installed() and not part.trusts(str(main))
    body = {
        "numStartups": 3,
        "projects": {
            str(main): {"hasTrustDialogAccepted": True, "allowedTools": []},
            # Claude Code writes `false` for a directory below a trusted one.
            str(main / "sub"): {"hasTrustDialogAccepted": False},
        },
    }
    path.parent.mkdir()
    path.write_text(json.dumps(body))
    path.chmod(0o644)
    assert part.installed()
    assert part.trusts(str(main)) and part.trusts(str(main / "sub"))
    # A worktree in a different place, by the worktree rule.
    assert part.trusts(str(away)) and not part.trusts(str(other))
    assert part.ensure(str(away))
    after = json.loads(path.read_text())
    assert after["projects"][str(away)] == {"hasTrustDialogAccepted": True}
    assert not part.ensure(str(other))
    assert part.grant(str(other)) and not part.grant(str(other))
    after = json.loads(path.read_text())
    assert after["numStartups"] == 3
    assert after["projects"][str(main)]["allowedTools"] == []
    assert after["projects"][str(other)] == {"hasTrustDialogAccepted": True}
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_claude_trust_files(tmp_path: Path) -> None:
    path = tmp_path / ".claude.json"
    part = ClaudeTrust("hyperspace-test-no-claude", path)
    # A file that does not exist.
    assert part.grant(str(tmp_path))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert part.trusts(str(tmp_path / "below"))
    # A file that is not a JSON object stays as it is.
    path.write_text("[1]")
    assert not part.trusts(str(tmp_path))
    with pytest.raises(OSError, match="not a JSON object"):
        part.grant(str(tmp_path))
    assert path.read_text() == "[1]"


def test_agy_trust(tmp_path: Path) -> None:
    part = AgyTrust(tmp_path / "data", "hyperspace-test-no-agy")
    main = make_repo(tmp_path / "repo")
    tree = add_worktree(main, main / ".claude" / "worktrees" / "w")
    assert not part.installed() and not part.trusts(str(main))
    assert part.grant(str(main)) and not part.grant(str(main))
    path = tmp_path / "data" / "settings.json"
    body = json.loads(path.read_text())
    body["permissions"] = {"allow": ["command(hyperspace)"]}
    path.write_text(json.dumps(body))
    # agy compares the exact path, so a subdirectory is not trusted.
    (main / "sub").mkdir()
    assert not part.trusts(str(main / "sub"))
    assert part.trusts(str(tree))
    assert part.ensure(str(tree))
    body = json.loads(path.read_text())
    assert body["trustedWorkspaces"] == [str(main), str(tree)]
    assert body["permissions"] == {"allow": ["command(hyperspace)"]}
    assert part.ensure(str(tree))
    assert json.loads(path.read_text())["trustedWorkspaces"] == [str(main), str(tree)]


def test_codex_trust(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('# my settings\nmodel = "m"\n')
    part = CodexTrust(home, "hyperspace-test-no-codex")
    main = make_repo(tmp_path / "repo")
    (main / "sub").mkdir()
    away = add_worktree(main, tmp_path / "away")
    plain = tmp_path / "plain"
    plain.mkdir()
    assert part.installed() and not part.trusts(str(main))
    # Codex keys a repository by its main checkout.
    assert part.grant(str(main / "sub")) and not part.grant(str(main))
    assert part.trusts(str(main)) and part.ensure(str(away))
    assert not part.trusts(str(plain))
    assert part.grant(str(plain)) and part.trusts(str(plain))
    text = config.read_text()
    assert text.startswith('# my settings\nmodel = "m"\n')
    assert f'[projects."{main}"]\ntrust_level = "trusted"' in text
    assert f'[projects."{plain}"]\ntrust_level = "trusted"' in text
    assert str(away) not in text and str(main / "sub") not in text
    # An entry of the workspace itself wins over its main checkout.
    denied = main / "denied"
    denied.mkdir()
    with config.open("a") as out:
        out.write(f'\n[projects."{denied}"]\ntrust_level = "untrusted"\n')
    assert not part.trusts(str(denied))
    assert part.grant(str(denied)) and part.trusts(str(denied))
    assert config.read_text().count(str(denied)) == 1
    config.write_text("projects = 1\n")
    with pytest.raises(OSError, match="not a table"):
        part.grant(str(plain / "x"))


def test_refusal_names_the_checks() -> None:
    text = trust_mod.refusal(
        "Claude Code", "hooks in .claude/", "/w/new", ["Claude Code", "agy"]
    )
    assert text.startswith("not started: Claude Code does not trust the workspace")
    assert "own files: hooks in .claude/." in text
    assert "Hyperspace does not ask the user" in text
    assert text.endswith(
        "again with --trust, or run:\n  hyperspace trust /w/new\n"
        "Both trust the workspace in each installed harness: Claude Code, agy."
    )
    assert "on h1" in trust_mod.launcher_reason("agy", "/w/new", "h1")
    # A path in a suggested command is quoted for the shell.
    odd = "/w/a b$(x)"
    assert "hyperspace trust '/w/a b$(x)'" in trust_mod.refusal("c", "e", odd)
    assert "\"hyperspace trust '/w/a b$(x)'\"" in trust_mod.launcher_reason(
        "c", odd, "h1"
    )


def test_trust_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr("shutil.which", lambda name: None)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    # No harness is installed: no program, no configuration.
    assert cli.main(["trust"]) == 1
    assert "no installed harness" in capsys.readouterr().err
    assert cli.main(["trust", "--harness", "claude-code", "--check"]) == 1
    assert capsys.readouterr().out == f"Claude Code: does not trust {work}\n"
    assert cli.main(["trust", "--harness", "claude-code"]) == 0
    assert capsys.readouterr().out == f"Claude Code: trusts {work} (added)\n"
    # Now Claude Code has its configuration, so it counts as installed.
    assert cli.main(["trust", "."]) == 0
    assert capsys.readouterr().out == f"Claude Code: trusts {work} (already)\n"
    assert cli.main(["trust", "--check", str(work)]) == 0
    assert cli.main(["trust", str(tmp_path / "missing")]) == 1
    assert "is not a directory" in capsys.readouterr().err


def test_trust_command_continues_after_a_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / ".claude.json").write_text("not json")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    data = tmp_path / "agy-data"
    data.mkdir()
    (data / "settings.json").write_text("{}")
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(data))
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert cli.main(["trust", str(tmp_path)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"Claude Code: cannot trust {tmp_path}:")
    assert out[1] == f"Antigravity CLI: trusts {tmp_path} (added)"
    assert json.loads((data / "settings.json").read_text()) == {
        "trustedWorkspaces": [str(tmp_path)]
    }


def test_each_builtin_harness_has_a_trust_part() -> None:
    for name in ("claude-code", "agy"):
        assert registry.get(name).trust is not None, name
