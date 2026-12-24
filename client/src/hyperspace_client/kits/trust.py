"""The kit of the trust parts: the main checkout of a git worktree, and the
atomic write of a configuration file. See "Worktrees" and "The trust part"
in the workspace trust spec."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def _git_entry(path: Path) -> Path | None:
    """The `.git` entry of the nearest directory, `path` or a parent, that
    has one."""
    for here in (path, *path.parents):
        entry = here / ".git"
        if entry.exists():
            return entry
    return None


def main_checkout(path: str) -> str | None:
    """The root of the main working tree of the git repository that holds
    `path`, or None if there is no repository or it is bare. Reads files
    only: it does not run git."""
    entry = _git_entry(Path(os.path.realpath(path)))
    if entry is None:
        return None
    if entry.is_symlink():
        # git never makes `.git` a link. A link to the `.git` file of a
        # real worktree would pass the back-reference check below.
        return None
    if entry.is_dir():
        return str(entry.parent)
    try:
        line = entry.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not line.startswith("gitdir:"):
        return None
    gitdir = (entry.parent / line.removeprefix("gitdir:").strip()).resolve()
    try:
        common = (gitdir / "commondir").read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    common_dir = (gitdir / common).resolve()
    if common_dir.name != ".git":
        return None
    # The files of the worktree can be forged, so the main repository must
    # confirm the link: the gitdir is in its `worktrees/`, and its `gitdir`
    # file names this `.git` file, as `git worktree add` writes them.
    if gitdir.parent != common_dir / "worktrees":
        return None
    try:
        back = (gitdir / "gitdir").read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if os.path.realpath(gitdir / back) != os.path.realpath(entry):
        return None
    return str(common_dir.parent)


def linked_worktree_of(workspace: str) -> str | None:
    """The main checkout of `workspace` if `workspace` is the root of a
    linked worktree, else None."""
    real = os.path.realpath(workspace)
    if not os.path.isfile(os.path.join(real, ".git")):
        return None
    main = main_checkout(real)
    return main if main is not None and main != real else None


def replace_file(path: Path, text: str) -> None:
    """Write `text` to `path` atomically: a temporary file in the same
    directory, then a rename. Write the file at its real path, so that a
    symbolic link stays a link. Keep the mode of the old file; a new file
    gets 0600. Raises OSError."""
    real = Path(os.path.realpath(path))
    try:
        mode = real.stat().st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o600
    real.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{real.name}.", dir=real.parent)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(text)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
