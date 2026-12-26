"""Live discovery of agent skills from SKILL.md files.

Goals does not maintain a registry of skills. It discovers them at runtime from
the agents' own skill directories plus the skills it ships itself. This is the
single source of truth for "what skills exist," replacing the old static
``registries/skills.yml`` catalog.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

# Matches a YAML frontmatter fence (`---`) on its own line, so a `---` inside a
# description value or the markdown body never splits the frontmatter.
_FENCE_RE = re.compile(r"(?m)^---[ \t]*$")

CLAUDE_SKILLS_DIR = Path.home() / ".claude" / "skills"
CODEX_SKILLS_DIR = Path.home() / ".agents" / "skills"
LEGACY_CODEX_SKILLS_DIR = Path.home() / ".codex" / "skills"

# Install targets — where the optional `goals skills install` copies bundled
# skills so a native agent can invoke them directly.
TARGET_DIRS = {"claude": CLAUDE_SKILLS_DIR, "codex": CODEX_SKILLS_DIR}

_MAX_DESCRIPTION = 120

# Source labels and their precedence when the same skill appears in several
# places (lowest wins for the displayed description/path).
_SOURCE_PRECEDENCE = {"claude": 0, "codex": 1, "bundled": 2}
# Sources that correspond to an agent that natively auto-discovers the skill.
# "bundled" is goals' own package dir — no agent reads it until it is installed.
_AGENT_SOURCES = {"claude", "codex"}


class DiscoveredSkill(BaseModel):
    """A skill found by scanning SKILL.md files.

    ``name`` is the skill's directory name (the canonical identity used for
    dedupe). ``sources`` is where it was found; ``agents`` is the subset of
    sources an agent natively invokes (so an empty ``agents`` means "exists but
    no agent auto-discovers it yet").
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    capabilities: list[str] = Field(default_factory=list)
    sources: list[str]
    agents: list[str]
    path: str


# Built-in skills that were renamed. Saved loop designs may still list the old
# name, so it counts as present whenever its replacement is.
RETIRED_SKILL_NAMES = {
    "goals-problem-solving": "goals-plan",
    "goals-critique": "goals-reflect",
}


def find_skill_by_name(by_name: dict[str, DiscoveredSkill], name: str) -> DiscoveredSkill | None:
    """Look up ``name`` in ``by_name``, falling back to its replacement if retired."""
    return by_name.get(name) or by_name.get(RETIRED_SKILL_NAMES.get(name, ""))


class SkillInstallResult(BaseModel):
    """Outcome of installing one bundled skill into one target dir.

    ``status`` is one of: ``installed`` (newly copied), ``current`` (already
    present and identical), ``overwritten`` (replaced under ``--force``), or
    ``blocked`` (a differing same-named skill exists; left untouched to avoid
    clobbering something we did not create).
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    target: str
    status: str


class SkillInstallReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[SkillInstallResult]


def bundled_skills_root() -> Path:
    """Locate goals' own bundled skills.

    Prefers the packaged location (``goals/bundled_skills`` inside the installed
    package, placed there by the hatch ``force-include`` mapping). Falls back to
    the repo-root ``skills/`` directory for editable/dev installs. The packaged
    check comes first so the fragile parents[] path is only ever the dev
    fallback — avoiding the wheel-path bug the old registries loader had.
    """
    package_dir = Path(__file__).resolve().parent  # .../goals
    packaged = package_dir / "bundled_skills"
    if packaged.is_dir():
        return packaged
    return package_dir.parents[1] / "skills"  # repo-root/skills (editable/dev)


def discover_skills(
    *,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    codex_legacy_dir: Path | None = None,
    bundled_dir: Path | None = None,
) -> list[DiscoveredSkill]:
    """Scan the three skill sources and return deduped, sorted skills.

    Dirs are overridable for testing. Scanning is top-level only
    (``<source>/<dir>/SKILL.md``) — sub-skills nested deeper are ignored. A
    missing source dir is skipped; a malformed or nameless ``SKILL.md`` is
    skipped without raising.
    """
    codex_roots = [codex_dir if codex_dir is not None else CODEX_SKILLS_DIR]
    if codex_legacy_dir is not None:
        codex_roots.append(codex_legacy_dir)
    elif codex_dir is None:
        codex_roots.append(LEGACY_CODEX_SKILLS_DIR)
    sources: list[tuple[str, Path]] = [
        ("claude", claude_dir if claude_dir is not None else CLAUDE_SKILLS_DIR),
        *[("codex", root) for root in codex_roots],
        ("bundled", bundled_dir if bundled_dir is not None else bundled_skills_root()),
    ]

    # dir_name -> {source_label: (description, capabilities, skill_md_path)}
    merged: dict[str, dict[str, tuple[str, list[str], Path]]] = {}
    for label, root in sources:
        for dir_name, (description, capabilities, path) in _scan_source(root).items():
            # The modern Codex skill root is ~/.agents/skills; keep the legacy
            # ~/.codex/skills root as a compatibility fallback without letting it
            # shadow the primary path for the same skill.
            merged.setdefault(dir_name, {}).setdefault(label, (description, capabilities, path))

    skills: list[DiscoveredSkill] = []
    for dir_name in sorted(merged):
        by_label = merged[dir_name]
        best = min(by_label, key=lambda label: _SOURCE_PRECEDENCE[label])
        description, _capabilities, path = by_label[best]
        capabilities = sorted(
            capability
            for _, source_capabilities, _ in by_label.values()
            for capability in source_capabilities
        )
        present = set(by_label)
        skills.append(
            DiscoveredSkill(
                name=dir_name,
                description=description,
                capabilities=capabilities,
                sources=sorted(present, key=lambda label: _SOURCE_PRECEDENCE[label]),
                agents=sorted(present & _AGENT_SOURCES),
                path=str(path),
            )
        )
    return skills


def _scan_source(root: Path) -> dict[str, tuple[str, list[str], Path]]:
    """Return {dir_name: (description, capabilities, skill_md_path)} for one source dir."""
    found: dict[str, tuple[str, list[str], Path]] = {}
    if not root.is_dir():
        return found
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        parsed = _parse_skill_md(skill_md)
        if parsed is None:
            continue
        found[entry.name] = (parsed[1], parsed[2], skill_md)
    return found


def _parse_skill_md(path: Path) -> tuple[str, str, list[str]] | None:
    """Return (name, description, capabilities) from SKILL.md frontmatter, or None if invalid.

    Splits only on a ``---`` fence that sits on its own line, so a ``---`` inside
    a value or the body never corrupts the frontmatter. Non-UTF8, unreadable,
    malformed-YAML, non-dict, and nameless files are skipped without raising
    (``UnicodeDecodeError`` is a ``ValueError``, not an ``OSError``, so it is
    caught explicitly).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    parts = _FENCE_RE.split(text, maxsplit=2)
    if len(parts) < 3 or parts[0].strip():
        return None
    try:
        data = yaml.safe_load(parts[1])
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    description = data.get("description", "")
    if not isinstance(description, str):
        description = str(description)
    capabilities = data.get("capabilities", [])
    if isinstance(capabilities, str):
        parsed_capabilities = [capabilities.strip()] if capabilities.strip() else []
    elif isinstance(capabilities, list):
        parsed_capabilities = [str(item).strip() for item in capabilities if str(item).strip()]
    else:
        parsed_capabilities = []
    return name.strip(), description.strip(), parsed_capabilities


def install_bundled_skills(
    targets: list[str],
    *,
    force: bool = False,
    bundled_dir: Path | None = None,
    target_dirs: dict[str, Path] | None = None,
) -> SkillInstallReport:
    """Copy goals' bundled skills into the chosen agent dir(s).

    Collision-safe: a same-named skill that already exists and differs is left
    untouched (``blocked``) unless ``force`` is set — overwriting a user's own
    skill would be data loss. Assumes an unpacked install (the module already
    relies on a filesystem layout via ``Path(__file__)``), which is always the
    case for ``uv``/``pip`` installs.
    """
    bundled = bundled_dir if bundled_dir is not None else bundled_skills_root()
    dirs = target_dirs if target_dirs is not None else TARGET_DIRS
    src_skills = (
        sorted(p for p in bundled.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())
        if bundled.is_dir()
        else []
    )

    results: list[SkillInstallResult] = []
    for target in targets:
        root = dirs[target]
        for src in src_skills:
            status = _install_one(src, root / src.name, force=force)
            results.append(SkillInstallResult(name=src.name, target=target, status=status))
    return SkillInstallReport(results=results)


def _install_one(src: Path, dest: Path, *, force: bool) -> str:
    # A symlinked dest is never goals' own. Never follow or delete its target:
    # under --force we unlink only the link itself, otherwise we leave it alone.
    if dest.is_symlink():
        if not force:
            return "blocked"
        dest.unlink()
        _copy_into_place(src, dest)
        return "overwritten"
    if not dest.exists():
        _copy_into_place(src, dest)
        return "installed"
    if _same_tree(src, dest):
        return "current"
    if force:
        _copy_into_place(src, dest)
        return "overwritten"
    return "blocked"


def _copy_into_place(src: Path, dest: Path) -> None:
    """Replace ``dest`` with a copy of ``src`` as atomically as practical.

    Copy to a temp folder, then swap via ``os.replace`` with a backup, so an
    interruption never leaves ``dest`` half-written. Both sit in a folder made by
    this call beside ``dest``, so nothing another run or the user put there is
    removed. Its name is dot-prefixed, so a crash leftover is ignored by discovery.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.goals-", dir=dest.parent))
    tmp, backup = work / "new", work / "old"
    finished = False
    try:
        shutil.copytree(src, tmp)
        if dest.exists():
            os.replace(dest, backup)
        try:
            os.replace(tmp, dest)
        except OSError:
            if backup.exists():
                os.replace(backup, dest)  # roll back to the original
            raise
        finished = True
    finally:
        if finished or not backup.exists():
            shutil.rmtree(work)
        else:
            # The roll back failed too: the backup is the only copy of the original.
            shutil.rmtree(tmp, ignore_errors=True)


def render_skills_list(skills: list[DiscoveredSkill]) -> str:
    if not skills:
        return (
            "No skills discovered in ~/.claude/skills, ~/.agents/skills, "
            "legacy ~/.codex/skills, or bundled."
        )
    lines = []
    for skill in skills:
        agents = ", ".join(skill.agents) if skill.agents else "not installed (bundled)"
        description = skill.description
        if len(description) > _MAX_DESCRIPTION:
            description = description[: _MAX_DESCRIPTION - 1].rstrip() + "…"
        lines.append(f"- {skill.name} [{agents}] — {description}")
    return "\n".join(lines)


def render_install_report(report: SkillInstallReport) -> str:
    if not report.results:
        return "No bundled skills to install."
    lines = [f"- {r.target}: {r.name} — {r.status}" for r in report.results]
    blocked = [r for r in report.results if r.status == "blocked"]
    if blocked:
        lines.append(
            "Note: blocked skills already exist and differ from goals' copy; "
            "rerun with --force to overwrite (this replaces your version)."
        )
    return "\n".join(lines)


def _same_tree(left: Path, right: Path) -> bool:
    """True if two skill directories have identical files and content.

    Returns False if either tree contains a symlink — we cannot safely confirm
    equality against an out-of-tree target, so the caller treats it as differing.
    """

    def files(root: Path) -> set[Path] | None:
        collected: set[Path] = set()
        for path in root.rglob("*"):
            if path.is_symlink():
                return None
            if path.is_file():
                collected.add(path.relative_to(root))
        return collected

    left_files = files(left)
    right_files = files(right)
    if left_files is None or right_files is None or left_files != right_files:
        return False
    return all((left / rel).read_bytes() == (right / rel).read_bytes() for rel in left_files)
