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
#: Phase one only: a goal that is already clear needs no questions, so its main skill is
#: loaded on this condition. The model judges it; Goals does not.
IF_UNCLEAR = "if the goal is open-ended or vague"

#: phase id -> (skill folder name, when to load it), the first one being the main skill.
PHASE_SKILLS: dict[str, tuple[tuple[str, str], ...]] = {
    "P1": (("goals-discovery", IF_UNCLEAR), ("goals-test", "when you write the criteria")),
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


def render_skill_line(
    skills: list[PhaseSkill], agent: Literal["claude", "codex"], *, unattended: bool = False
) -> str:
    """The handoff's instruction naming the phase's skills, or "" when the phase has none."""
    if not skills:
        return ""
    main, *later = skills
    where = "Skill tool" if agent == "claude" else f"open `{main.path}` if Codex has not listed it"
    load = f"the `{main.invoke}` skill now ({where}) and follow it for this phase."
    also = "".join(f" Also load `{skill.invoke}` {skill.when}." for skill in later)
    if main.when == NOW:
        return f"Load {load}{also}"
    skipped = "both skills" if later else "it"
    clear = (
        f"{main.when.capitalize()}, load {load}{also} If the goal already says what to change "
        f"and what the result should do, skip {skipped}"
    )
    if unattended:  # the gate refuses this phase without a recorded yes (goals.gates)
        return (
            f"{clear}. This run has nobody watching, so P1 cannot be accepted without the "
            "user's yes on record. If it is not there yet, ask once: `goals checkpoint record "
            'P1 alignment --kind understanding --status needs_user --needs-user --title '
            '"<your question>" --summary "<your approach>"`, then stop.'
        )
    return (
        f"{clear} and do not ask for a yes: do not run `goals assess pain` or "
        "`goals assess want` in this phase, because either one makes Goals wait for the "
        "user's yes."
    )
