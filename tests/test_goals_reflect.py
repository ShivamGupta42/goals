from __future__ import annotations

import re
from pathlib import Path

from goals.phase_workflows import COMPLETION_CRITIQUE_NUDGE

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "goals-reflect" / "SKILL.md"


def _text(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_goals_critique_skill_was_renamed() -> None:
    assert SKILL.is_file()
    assert not (REPO / "skills" / "goals-critique").exists()


def test_critique_command_still_leads_to_goals_reflect() -> None:
    command = REPO / "commands" / "critique.md"

    assert command.is_file(), "/goals:critique must keep working"
    assert "**goals-reflect**" in command.read_text(encoding="utf-8")


def test_completion_nudge_points_at_goals_reflect() -> None:
    assert "/goals:critique" in COMPLETION_CRITIQUE_NUDGE
    assert "goals-reflect" in COMPLETION_CRITIQUE_NUDGE


def test_nothing_still_names_the_old_skill() -> None:
    stale = []
    # The one place old names live on, so saved loop designs keep working.
    alias_map = REPO / "src" / "goals" / "skill_discovery.py"
    for path in [
        *REPO.glob("skills/**/*.md"),
        *REPO.glob("commands/*.md"),
        *REPO.glob("src/**/*.py"),
    ]:
        if path != alias_map and "goals-critique" in path.read_text(encoding="utf-8"):
            stale.append(str(path.relative_to(REPO)))

    assert stale == []


def test_goals_reflect_keeps_its_guard_lines() -> None:
    text = _text(SKILL)

    assert "## Outcome rules, never traded away" in text
    assert "You record 1 to 5 memory entries by hand." in text
    assert "No issue is filed without the user's recorded yes." in text
    assert "only after the user's reply closes it" in text
    assert "goals memory record" in text
    assert "goals memory absorb" in text
    assert "goals memory suggest" in text
    assert "goals memory sync" in text
    assert "dry-runs" in text and "`--apply` only if the user agrees" in text
    assert "(P4)" in text, "description must say when not to use it"


def test_goals_reflect_adds_no_new_commands_or_private_words() -> None:
    text = SKILL.read_text(encoding="utf-8")

    assert not re.search(r"goals\s+lessons?\b", text)
    for word in ("/Users/", "~/", "Maestri", "Plannotator", "ADHD", "Opus", "Sonnet", "Haiku"):
        assert word not in text
