from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SKILLS = REPO / "skills"
MAX_WORDS = 800
UNATTENDED_HEADING = "## When nobody is watching"
BLOCK_RE = re.compile(
    r"<!-- unattended-block:start -->\n(.*?)\n<!-- unattended-block:end -->", re.S
)

# Workflow skills that must carry the shared unattended block from skills/README.md.
WORKFLOW_SKILLS = (
    "goals-build",
    "goals-plan",
    "goals-test",
    "goals-review",
    "goals-ship",
    "goals-reflect",
)


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _shared_block() -> str:
    match = BLOCK_RE.search((SKILLS / "README.md").read_text(encoding="utf-8"))
    assert match, "skills/README.md must hold the shared unattended block between markers"
    block = match.group(1).strip()
    assert block, "the shared unattended block is empty"
    return block


def test_shared_block_keeps_its_core_rules() -> None:
    block = _normalise(_shared_block())

    assert "goals checkpoint record" in block
    assert "--status needs_user --needs-user" in block
    assert "--title" in block
    assert "goals decision record" in block
    assert "--by agent" in block
    assert "hand the turn back" in block
    assert "Silence never counts as agreement" in block
    assert "--unverified" in block


@pytest.mark.parametrize("name", WORKFLOW_SKILLS)
def test_workflow_skill_exists_and_is_short(name: str) -> None:
    skill_md = SKILLS / name / "SKILL.md"

    assert skill_md.is_file(), f"{skill_md} is missing"
    words = len(skill_md.read_text(encoding="utf-8").split())
    assert words <= MAX_WORDS, f"{skill_md} has {words} words; keep it to {MAX_WORDS}"


@pytest.mark.parametrize("name", WORKFLOW_SKILLS)
def test_workflow_skill_carries_the_shared_unattended_block(name: str) -> None:
    text = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")

    assert UNATTENDED_HEADING in text, f"{name} needs a '{UNATTENDED_HEADING}' section"
    section = text.split(UNATTENDED_HEADING, 1)[1]
    assert _normalise(_shared_block()) in _normalise(section), (
        f"{name}'s unattended block differs from the shared copy in skills/README.md"
    )


def test_goals_build_keeps_its_guard_lines() -> None:
    text = _normalise((SKILLS / "goals-build" / "SKILL.md").read_text(encoding="utf-8"))

    assert "Finished means the engine's checks are green." in text
    assert "goals phase verify P3" in text
    assert "Fix the copies inside this goal's scope" in text


def test_goals_plan_keeps_its_guard_lines() -> None:
    text = _normalise((SKILLS / "goals-plan" / "SKILL.md").read_text(encoding="utf-8"))

    assert "goals-problem-solving" in text
    assert "only then write tasks" in text
    assert "--proof auto --phase P3" in text
    assert "goals phase verify P2" in text


def test_goals_test_keeps_its_guard_lines() -> None:
    text = _normalise((SKILLS / "goals-test" / "SKILL.md").read_text(encoding="utf-8"))

    assert "never the real working folder" in text
    assert "Make two different, valid mistakes" in text
    assert "It must fail both times." in text
    assert "A syntax error, import error or setup crash does not count as caught." in text
    assert "Fix the matches within this goal's scope; list the rest in `known_gaps`." in text


def test_goals_review_keeps_its_guard_lines() -> None:
    text = _normalise((SKILLS / "goals-review" / "SKILL.md").read_text(encoding="utf-8"))

    assert "Give it the diff, the criteria and the evidence, nothing else" in text
    assert "Never skip this for a small or prose change." in text
    assert "Stop at a round with none or after round 3." in text
    assert "On BLOCKED in any phase, stop and go to step 7; never retry." in text
    assert "never call a self-review independent" in text
    assert "Rejecting or downgrading one needs a written reason." in text
    assert "pose 3 questions" in text
    assert "goals phase review P4" in text

def test_goals_ship_keeps_its_guard_lines() -> None:
    text = _normalise((SKILLS / "goals-ship" / "SKILL.md").read_text(encoding="utf-8"))

    assert "never `git add -A`" in text
    assert "stop and name the file" in text
    assert "Check every path that is, or will be, in the pull request" in text
    assert "outside the goal is no reason to stop" in text
    assert "leave it unstaged" in text
    assert "never force" in text
    assert "halt and report" in text
    assert "`goals finish`" in text
    assert "Never `--fill`" in text
    assert "waiting for the user to read it and merge it" in text
    assert "gh pr merge" not in text
    assert "--force" not in text
