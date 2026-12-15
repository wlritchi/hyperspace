"""The kit for a plugin directory that the client installs into a harness:
its version, and the path of the CLI for its hooks. See "Integration" in
the harness plugins spec."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path


def version(client: str, source: Path) -> str:
    """The plugin version for the client version `client` and the files in
    `source`. A dev client version can have a `+` part already."""
    digest = hashlib.sha256()
    for path in sorted(p for p in source.rglob("*") if p.is_file()):
        if "__pycache__" in path.parts:
            continue
        digest.update(str(path.relative_to(source)).encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    sep = "." if "+" in client else "+"
    return f"{client}{sep}{digest.hexdigest()[:8]}"


def cli_path() -> str | None:
    """The absolute path of the running CLI, for a hook environment with no
    `hyperspace` on the PATH."""
    found = shutil.which("hyperspace")
    if found:
        return os.path.realpath(found)
    arg = sys.argv[0] if sys.argv else ""
    if os.path.isabs(arg) and os.path.basename(arg) == "hyperspace":
        return arg
    return None
