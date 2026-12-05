"""Which bundled workflow skill each phase of the standard arc loads, and how to say so.

``PHASE_SKILLS`` is the one table. ``goals next`` reads it for the text handoff and for
``--json``; the command files in ``commands/`` spell the same names out in prose, and
``tests/test_phase_skills.py`` keeps both honest. The order follows ``skills/README.md``
and each skill's own description: the first entry is the skill to load now, the rest are
loaded when their moment comes inside the phase. Shipping (``goals-ship``) and the look
back (``goals-reflect``) belong to no phase, so ``commands/next.md`` names them instead.
"""

from __future__ import annotations

from typing import Literal

from goals.models import Phase, PhaseSkill
from goals.skill_discovery import bundled_skills_root

#: The Claude Code plugin name (``.claude-plugin/plugin.json``). A plugin skill is
#: invoked as ``<plugin>:<skill folder>``.
CLAUDE_PLUGIN = "goals"

NOW = "now"

#: phase id -> (skill folder name, when to load it), the first one being the main skill.
PHASE_SKILLS: dict[str, tuple[tuple[str, str], ...]] = {
    "P1": (("goals-discovery", NOW), ("goals-test", "when you write the criteria")),
    "P2": (("goals-plan", NOW),),
    "P3": (("goals-build", NOW), ("goals-test", "when you write the checks")),
    "P4": (
        ("goals-review", NOW),
        ("goals-test", "when you test that the checks catch bugs"),
    ),
}


def skills_for_phase(phase: Phase, agent: Literal["claude", "codex"]) -> list[PhaseSkill]:
    """The skills for ``phase``, named the way ``agent`` can load them.

    Only the standard arc is mapped. A loop built by hand can reuse an id such as ``P1``
    for something else, so a phase whose title is not the standard one gets no skills.
    """
    from goals.runtime import default_phases  # runtime imports a lot; keep it out of import time

    standard_titles = {p.phase_id: p.title for p in default_phases("")}
    if standard_titles.get(phase.phase_id) != phase.title:
        return []
    return [_phase_skill(name, when, agent) for name, when in PHASE_SKILLS.get(phase.phase_id, ())]


def _phase_skill(name: str, when: str, agent: Literal["claude", "codex"]) -> PhaseSkill:
    path = str(bundled_skills_root() / name / "SKILL.md")
    if agent == "claude":
        invoke = f"{CLAUDE_PLUGIN}:{name}"
        how = f'Skill tool: skill="{invoke}" (or type /{invoke})'
    else:
        invoke = f"${name}"
        how = f"Use the `{invoke}` skill; if Codex does not list it, read {path}"
    return PhaseSkill(name=name, when=when, invoke=invoke, how=how, path=path)


def render_skill_line(skills: list[PhaseSkill], agent: Literal["claude", "codex"]) -> str:
    """One imperative line for the handoff, or "" when the phase has no skills."""
    if not skills:
        return ""
    main, *later = skills
    if agent == "claude":
        line = f"Load the `{main.invoke}` skill now (Skill tool) and follow it for this phase."
    else:
        line = (
            f"Load the `{main.invoke}` skill now (open `{main.path}` if Codex has not listed it) "
            "and follow it for this phase."
        )
    for skill in later:
        line += f" Also load `{skill.invoke}` {skill.when}."
    return line
