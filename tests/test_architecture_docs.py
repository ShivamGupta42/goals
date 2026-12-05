"""Keep the architecture docs true to the code.

Checks `docs/architecture.md` and `docs/architecture/*.md`:

1. every `src/goals/...` path they name exists;
2. every `goals <subcommand>` they name (in code spans and code blocks) is a real
   CLI command;
3. the module map lists every module in `src/goals/` with its layer, and its
   layer arrows match the imports the code really makes (read with `ast`).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from typer.main import get_command

from goals.cli import app

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "goals"
DOCS = REPO / "docs"
MODULE_MAP = DOCS / "architecture" / "module-map.md"
MAP_PAGE = MODULE_MAP.relative_to(REPO).as_posix()
#: The Mermaid block on the module map whose arrows are checked carries this line.
ARROW_MARKER = "%% drift-test: layer arrows"

PATH_RE = re.compile(r"src/goals/[\w./-]*")
FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
SPAN_RE = re.compile(r"`([^`\n]+)`")
# `goals` followed by lowercase words: `goals phase verify P3` gives "phase verify".
COMMAND_RE = re.compile(r"(?<![\w/.:-])goals((?:[ \t]+[a-z][a-z0-9-]*)+)")
# A row of the module table: | `runtime.py` | core | ...
ROW_RE = re.compile(r"^\|\s*`([\w/]+\.py)`\s*\|\s*([a-z]+)\s*\|", re.MULTILINE)
NODE_RE = re.compile(r"^\s*([a-z]+)\[", re.MULTILINE)
ARROW_RE = re.compile(r"^\s*([a-z]+)\s*(-->|-\.->)\s*([a-z]+)\s*$", re.MULTILINE)


def _pages() -> list[Path]:
    return [DOCS / "architecture.md", *sorted((DOCS / "architecture").glob("*.md"))]


def _source_modules() -> list[str]:
    return sorted(
        path.relative_to(SRC).as_posix() for path in SRC.rglob("*.py") if path.name != "__init__.py"
    )


def test_architecture_pages_exist() -> None:
    assert (DOCS / "architecture.md").is_file()
    assert MODULE_MAP.is_file()
    assert len(_pages()) >= 5, "expected the overview plus detail pages in docs/architecture/"


def test_named_source_paths_exist() -> None:
    missing = []
    for page in _pages():
        for match in PATH_RE.finditer(page.read_text(encoding="utf-8")):
            path = match.group(0).rstrip(".")
            if not (REPO / path).exists():
                missing.append(f"{page.relative_to(REPO)} names {path}, which does not exist")
    assert not missing, "\n".join(missing)


def test_named_goals_commands_exist() -> None:
    root = get_command(app)
    unknown = []
    for page in _pages():
        text = page.read_text(encoding="utf-8")
        snippets = FENCE_RE.findall(text) + SPAN_RE.findall(FENCE_RE.sub("", text))
        for snippet in snippets:
            for match in COMMAND_RE.finditer(snippet):
                words = match.group(1).split()
                if not _is_command(words, root):
                    unknown.append(
                        f"{page.relative_to(REPO)} names `goals {' '.join(words)}`, "
                        "which is not a goals CLI command"
                    )
    assert not unknown, "\n".join(unknown)


def _is_command(words: list[str], command) -> bool:
    for word in words:
        commands = getattr(command, "commands", None)
        if commands is None:  # a command, not a group: the rest are its arguments
            return True
        if word not in commands:
            return False
        command = commands[word]
    return True


def test_module_map_lists_every_module() -> None:
    layers = _module_layers()
    modules = _source_modules()
    unplaced = [m for m in modules if m not in layers]
    stale = [m for m in layers if m not in modules]
    assert not unplaced, (
        f"Not on the module map: {', '.join(unplaced)}. Add a row to the module table "
        f"in {MAP_PAGE} with the module's layer."
    )
    assert not stale, f"{MAP_PAGE} lists modules that no longer exist: {', '.join(stale)}"
    nodes = set(NODE_RE.findall(_arrow_block()))
    unknown = sorted({layer for layer in layers.values() if layer not in nodes})
    assert not unknown, f"{MAP_PAGE}: layers in the table but not in the diagram: {unknown}"


def test_module_map_arrows_match_imports() -> None:
    layers = _module_layers()
    drawn = {(a, b): style for a, style, b in ARROW_RE.findall(_arrow_block())}
    used: dict[tuple[str, str], list[tuple[str, str, bool]]] = {}
    for module, layer in layers.items():
        path = SRC / module
        if not path.is_file():
            continue  # reported by test_module_map_lists_every_module
        for target, at_top in _goals_imports(path, module).items():
            other = layers.get(target)
            if other is not None and other != layer:
                used.setdefault((layer, other), []).append((module, target, at_top))
    problems = []
    for (a, b), imports in sorted(used.items()):
        module, target, _ = imports[0]
        if (a, b) not in drawn:
            problems.append(
                f"import missing from the diagram: {module} imports {target} "
                f"({a} -> {b}), but {MAP_PAGE} draws no {a} --> {b} arrow. "
                "Draw the arrow, or move a module to another layer in the table."
            )
        elif drawn[(a, b)] == "-->" and not any(top for _, _, top in imports):
            problems.append(
                f"{MAP_PAGE}: every {a} -> {b} import sits inside a function "
                f"(e.g. {module} imports {target}); draw it dashed: {a} -.-> {b}"
            )
        elif drawn[(a, b)] == "-.->" and any(top for _, _, top in imports):
            top_level = next((m, t) for m, t, top in imports if top)
            problems.append(
                f"{MAP_PAGE}: {top_level[0]} imports {top_level[1]} at module level; "
                f"draw {a} -.-> {b} as a solid arrow: {a} --> {b}"
            )
    for a, b in sorted(set(drawn) - set(used)):
        problems.append(
            f"stale arrow: {MAP_PAGE} draws {a} --> {b}, but no module in {a} imports "
            f"one in {b}. Remove the arrow."
        )
    assert not problems, "\n".join(problems)


def _module_layers() -> dict[str, str]:
    return dict(ROW_RE.findall(MODULE_MAP.read_text(encoding="utf-8")))


def _arrow_block() -> str:
    text = MODULE_MAP.read_text(encoding="utf-8")
    blocks = [block for block in FENCE_RE.findall(text) if ARROW_MARKER in block]
    assert len(blocks) == 1, f"{MAP_PAGE} needs exactly one Mermaid block with '{ARROW_MARKER}'"
    return blocks[0]


def _goals_imports(path: Path, module: str) -> dict[str, bool]:
    """The goals modules ``path`` imports, each with True when one import is at module level."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    module_level = {id(node) for node in tree.body}
    found: dict[str, bool] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            raise AssertionError(
                f"{path.relative_to(REPO)}:{node.lineno} uses a relative import, which this "
                "test does not map to a module. Write it as `from goals.<module> import ...`."
            )
        if isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            target = _module_file(name)
            if target is not None and target != module:
                found[target] = found.get(target, False) or id(node) in module_level
    return found


def _module_file(dotted: str) -> str | None:
    """``goals.schemas.core`` -> ``schemas/core.py``; a package or non-goals name -> None."""
    parts = dotted.split(".")
    if parts[0] != "goals":
        return None
    for end in range(len(parts), 1, -1):
        relative = "/".join(parts[1:end]) + ".py"
        if (SRC / relative).is_file():
            return relative
    return None
