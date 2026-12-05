"""Goals' own text must not push an agent toward commands Claude Code refuses.

The bench pass of 2026-12-05 had 66 refused commands in 27 runs. About half were a
`cd` in front of `git` in one command line, which Claude Code's own guard refuses (a
permission rule cannot lift it). The rest were `env -C`, `sh -c`, `( )` groups, `$var`,
a `VAR=x` prefix and a heredoc holding JSON. The one form that worked for `goals` was
a single call: `cd <worktree> && goals ...`; a bare `cd` in an earlier call is gone by
the next one. These tests keep the handoff, the command files and the skills on that
form, with `git -C` for git.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from goals.git_ops import GIT_ALONE, NO_CARRY_OVER, git_in, goals_in
from goals.mode_a import build_mode_a_plan
from goals.models import GoalSnapshot, WorktreeLease
from goals.runtime import default_phases

ROOT = Path(__file__).resolve().parents[1]

#: A `cd <folder>` chained to anything but a `goals` command or a test run: `&& git ...`,
#: `;` or `||`. `cd <folder> && goals ...` is the one form that works, and so does
#: `cd <folder> && python3 -m pytest` (both ran unrefused in the 2026-12-05 pass).
CD_NOT_TO_GOALS = re.compile(
    r"\bcd\s+\S+\s*(?:&&(?!\s*(?:goals\b|python3 -m pytest\b))|;|\|\|)"
)
#: Shapes that run another program, which the bench never allows and no text should suggest.
SHELL_SHAPES = ("env -C", "sh -c", "bash -c", "zsh -c")


def _snapshot(tmp_path: Path) -> tuple[GoalSnapshot, Path]:
    base = tmp_path / "app"
    worktree = tmp_path / "app-demo"
    base.mkdir()
    (worktree / "tests").mkdir(parents=True)
    (worktree / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    snapshot = GoalSnapshot(
        goal_id="demo",
        objective="Improve Mode A",
        topology=WorktreeLease(
            base_repo=str(base),
            base_branch="main",
            worktree_path=str(worktree),
            branch="goal/demo",
        ),
        phases=default_phases("Improve Mode A"),
        current_phase="P1",
    )
    return snapshot, worktree


@pytest.fixture
def handoffs(monkeypatch, tmp_path: Path) -> dict[str, tuple[str, Path]]:
    monkeypatch.setattr("goals.mode_a.adapter_check", lambda name: (name == "claude", "ok"))
    snapshot, worktree = _snapshot(tmp_path)
    return {
        "short": (build_mode_a_plan(snapshot, "claude", full=False).prompt, worktree),
        "full": (build_mode_a_plan(snapshot, "claude", full=True).prompt, worktree),
    }


def test_the_helpers_build_the_one_call_form_and_quote_odd_paths() -> None:
    assert goals_in("/w/app-demo", "goals next") == "cd /w/app-demo && goals next"
    assert goals_in("/w/my app", "goals next") == "cd '/w/my app' && goals next"
    assert git_in("/w/app-demo") == "git -C /w/app-demo"
    assert git_in("/w/my app") == "git -C '/w/my app'"
    assert "does not carry over" in NO_CARRY_OVER


@pytest.mark.parametrize("kind", ["short", "full"])
def test_goals_next_text_chains_a_cd_only_to_goals(handoffs, kind: str) -> None:
    text, _ = handoffs[kind]
    assert not CD_NOT_TO_GOALS.search(text), CD_NOT_TO_GOALS.search(text)


@pytest.mark.parametrize("kind", ["short", "full"])
def test_goals_next_text_prints_the_one_call_form_and_git_dash_c(handoffs, kind: str) -> None:
    text, worktree = handoffs[kind]
    assert f"cd {worktree} && goals <args>" in text
    assert NO_CARRY_OVER in text
    assert f"cd {worktree} && python3 -m pytest -q" in text
    assert f"git -C {worktree} <args>` {GIT_ALONE}" in text


@pytest.mark.parametrize("kind", ["short", "full"])
def test_goals_next_text_keeps_evidence_files_out_of_shell_heredocs(handoffs, kind: str) -> None:
    text, _ = handoffs[kind]
    assert "heredoc" in text
    assert "file-writing tool" in text


def _text_files() -> list[Path]:
    files = sorted((ROOT / "commands").glob("*.md"))
    files += sorted((ROOT / "skills").glob("*/SKILL.md"))
    files.append(ROOT / "skills" / "README.md")
    return files


@pytest.mark.parametrize("path", _text_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_command_and_skill_files_chain_a_cd_only_to_goals(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not CD_NOT_TO_GOALS.search(text), CD_NOT_TO_GOALS.search(text)
    for shape in SHELL_SHAPES:
        assert shape not in text


@pytest.mark.parametrize("name", ["create.md", "next.md"])
def test_command_files_print_the_one_call_form_and_git_dash_c(name: str) -> None:
    text = " ".join((ROOT / "commands" / name).read_text(encoding="utf-8").split())
    assert "&& goals check`" in text
    assert NO_CARRY_OVER in text
    assert "git -C <" in text
    assert GIT_ALONE in text
    assert "heredoc" in text


def test_create_command_runs_goals_next_in_one_call() -> None:
    text = (ROOT / "commands" / "create.md").read_text(encoding="utf-8")
    assert "`cd <path> && goals next --agent claude`" in text
