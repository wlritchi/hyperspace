"""The boundary between the core of the client and the harness plugins. See
"Proof of the boundary" in the harness plugins spec.

The core is each module of `hyperspace_client` that is not in `builtin/`.
It must not import a harness plugin: only the registry loads them, through
their entry points. It must not name a harness, except on the lines that
`ALLOWED` permits.
"""

import ast
import importlib.metadata
import re
from pathlib import Path

import pytest

from hyperspace_client import registry

PACKAGE = Path(__file__).resolve().parent.parent / "client/src/hyperspace_client"
CORE = sorted(p for p in PACKAGE.rglob("*.py") if "builtin" not in p.parts)
# A harness name at the start of a word. "ClaudeCode" and "_agy" match.
WORD = re.compile(r"(?<![a-z])(claude|agy|codex|antigravity)", re.IGNORECASE)
# The name of a document, for example "the agy sessions spec", is not
# knowledge of a harness.
SPEC_NAME = re.compile(r"\bspecs?\b")

# The top-level definitions of the core that can name a harness, with the
# reason. Phases 2 and 3 of the harness plugins plan remove the entries
# that have a phase.
ALLOWED: dict[tuple[str, str], str] = {
    ("registry.py", "DEFAULT"): "the default harness of a command",
    ("registry.py", "FIRST"): "the order of 'The current session'",
    ("cli.py", "cmd_agy_plugin"): "phase 3: `hyperspace harness install`",
    ("cli.py", "cmd_attach"): "phase 3: attach uses only the driver primitives",
    ("cli.py", "build_parser"): "phase 3: the `agy-plugin` command",
    ("attach.py", "*"): "phase 3: attach uses only the driver primitives",
    ("config.py", "*"): "phase 3: the settings tables of each harness",
}


def _owners(tree: ast.Module, lines: int) -> list[str]:
    """The top-level definition of each line. A comment belongs to the
    statement after it."""
    owners = ["<end>"] * (lines + 2)
    start = 1
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.ClassDef):
            name = node.name
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = ",".join(t.id for t in targets if isinstance(t, ast.Name))
            first = node.lineno
        elif isinstance(node, ast.Expr) and node is tree.body[0]:
            name, first = "<docstring>", node.lineno
        else:
            name, first = f"<line {node.lineno}>", node.lineno
        end = node.end_lineno or first
        for line in range(start, end + 1):
            owners[line] = name
        start = end + 1
    return owners


def _imports(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module))
            found += [(node.lineno, f"{node.module}.{a.name}") for a in node.names]
    return found


def _plugin_modules() -> set[str]:
    """The top-level packages of the plugins that are installed, other than
    `hyperspace_client`."""
    out = {"hyperspace_client.builtin"}
    for point in importlib.metadata.entry_points(group=registry.GROUP):
        root = point.module.split(".")[0]
        if root != "hyperspace_client":
            out.add(root)
    return out


@pytest.mark.parametrize("path", CORE, ids=lambda p: str(p.relative_to(PACKAGE)))
def test_a_core_module_imports_no_plugin(path: Path) -> None:
    plugins = _plugin_modules()
    tree = ast.parse(path.read_text())
    bad = [
        f"{path.name}:{line}: {name}"
        for line, name in _imports(tree)
        if any(name == p or name.startswith(p + ".") for p in plugins)
    ]
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("path", CORE, ids=lambda p: str(p.relative_to(PACKAGE)))
def test_a_core_module_names_no_harness(path: Path) -> None:
    text = path.read_text()
    lines = text.splitlines()
    owners = _owners(ast.parse(text), len(lines))
    rel = str(path.relative_to(PACKAGE))
    bad: list[str] = []
    for number, line in enumerate(lines, start=1):
        owner = owners[number]
        if (rel, owner) in ALLOWED or (rel, "*") in ALLOWED:
            continue
        for match in WORD.finditer(line):
            if SPEC_NAME.search(line, match.end()):
                continue
            bad.append(f"{rel}:{number} ({owner}): {line.strip()}")
            break
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize(
    "path",
    sorted(PACKAGE.glob("skills/*/SKILL.md.in")),
    ids=lambda p: str(p.relative_to(PACKAGE)),
)
def test_a_skill_template_names_no_harness(path: Path) -> None:
    """The words of each harness come from its vocabulary (see
    `guidance`)."""
    bad = [
        f"{number}: {line.strip()}"
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if WORD.search(line)
    ]
    assert not bad, "\n".join(bad)


def test_each_allowed_entry_is_used() -> None:
    """An entry of `ALLOWED` that no line needs must go."""
    used: set[tuple[str, str]] = set()
    for path in CORE:
        text = path.read_text()
        lines = text.splitlines()
        owners = _owners(ast.parse(text), len(lines))
        rel = str(path.relative_to(PACKAGE))
        for number, line in enumerate(lines, start=1):
            if any(not SPEC_NAME.search(line, m.end()) for m in WORD.finditer(line)):
                used.add((rel, owners[number]))
                used.add((rel, "*"))
    assert set(ALLOWED) - used == set()
