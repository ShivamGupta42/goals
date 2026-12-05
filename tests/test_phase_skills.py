"""Each phase names the skill an agent must load, with the name the host really accepts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals import cli
from goals.cli import app
from goals.mode_a import build_mode_a_plan
from goals.models import GoalSnapshot, WorktreeLease
from goals.phase_skills import IF_UNCLEAR, PHASE_SKILLS, skills_for_phase
from goals.runtime import default_phases
from goals.skill_discovery import RETIRED_SKILL_NAMES
from goals.workflows import WorkflowNext

REPO = Path(__file__).resolve().parents[1]
SKILLS = REPO / "skills"
runner = CliRunner()

# Expected names per phase, first one is the skill to load now. Spelled out here on
# purpose: this is the reading of skills/README.md and each skill's description.
EXPECTED = {
    "P1": ["goals-discovery", "goals-test"],
    "P2": ["goals-plan"],
    "P3": ["goals-build", "goals-test"],
    "P4": ["goals-review", "goals-test"],
}


def _snapshot(tmp_path: Path, phase_id: str) -> GoalSnapshot:
    return GoalSnapshot(
        goal_id="demo",
        objective="Improve routing",
        topology=WorktreeLease(
            base_repo=str(tmp_path),
            base_branch="main",
            worktree_path=str(tmp_path),
            branch="goal/demo",
        ),
        phases=default_phases("Improve routing"),
        current_phase=phase_id,
    )


@pytest.fixture(autouse=True)
def _adapters_ready(monkeypatch) -> None:
    monkeypatch.setattr("goals.mode_a.adapter_check", lambda name: (True, "ok"))


def _next_json(monkeypatch, tmp_path: Path, phase_id: str, agent: str) -> dict:
    snapshot = _snapshot(tmp_path, phase_id)
    plan = build_mode_a_plan(snapshot, agent, full=False)
    monkeypatch.setattr(
        cli, "next_workflow", lambda *a, **k: WorkflowNext(snapshot, plan, tmp_path / "d.html")
    )
    result = runner.invoke(app, ["next", "--json", "--agent", agent])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


# --- (a) `goals next --json` lists the right skills for each phase ---------- #
@pytest.mark.parametrize("phase_id", sorted(EXPECTED))
def test_next_json_lists_the_skills_for_the_phase_claude(
    monkeypatch, tmp_path: Path, phase_id: str
) -> None:
    data = _next_json(monkeypatch, tmp_path, phase_id, "claude")

    assert data["current_phase"] == phase_id
    assert [s["name"] for s in data["skills"]] == EXPECTED[phase_id]
    first = data["skills"][0]
    assert first["when"] == (IF_UNCLEAR if phase_id == "P1" else "now")
    assert first["invoke"] == f"goals:{first['name']}"
    assert "Skill tool" in first["how"] and first["invoke"] in first["how"]
    assert Path(first["path"]).name == "SKILL.md" and Path(first["path"]).is_file()


@pytest.mark.parametrize("phase_id", sorted(EXPECTED))
def test_next_json_lists_the_skills_for_the_phase_codex(
    monkeypatch, tmp_path: Path, phase_id: str
) -> None:
    data = _next_json(monkeypatch, tmp_path, phase_id, "codex")

    assert [s["name"] for s in data["skills"]] == EXPECTED[phase_id]
    for skill in data["skills"]:
        assert skill["invoke"] == f"${skill['name']}"
        assert Path(skill["path"]).is_file()
        assert skill["path"] in skill["how"]  # the file path is the fallback


def test_next_json_from_a_real_goal_names_the_first_phase_skill(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    for cmd in (
        ["git", "init", "-b", "feature"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
        ["git", "commit", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=tmp_path, check=True, stdout=subprocess.PIPE)
    from goals.runtime import create_goal

    create_goal("route skills", tmp_path, workspace="in_place")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["next", "--json", "--agent", "claude"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["current_phase"] == "P1"
    assert data["skills"][0]["invoke"] == "goals:goals-discovery"


def test_a_phase_of_a_custom_loop_gets_no_skills(tmp_path: Path) -> None:
    """A loop built by hand can reuse the id P1 for something else: name nothing then."""
    snapshot = _snapshot(tmp_path, "P1")
    custom = snapshot.phases[0].model_copy(update={"title": "Write the quarterly report"})
    assert skills_for_phase(custom, "claude") == []
    renamed = snapshot.model_copy(update={"phases": [custom, *snapshot.phases[1:]]})

    plan = build_mode_a_plan(renamed, "claude", full=False)

    assert plan.skills == []
    assert "skill now" not in plan.prompt


def test_the_table_only_names_current_bundled_skills() -> None:
    names = {name for entries in PHASE_SKILLS.values() for name, _ in entries}

    for name in names:
        assert (SKILLS / name / "SKILL.md").is_file(), f"{name} has no skill folder"
        assert name not in RETIRED_SKILL_NAMES, f"{name} is a retired name"
    assert {phase: [n for n, _ in e] for phase, e in PHASE_SKILLS.items()} == EXPECTED
    # Only phase one loads its main skill on a condition: a clear goal needs no questions.
    assert {phase: entries[0][1] for phase, entries in PHASE_SKILLS.items()} == {
        "P1": IF_UNCLEAR, "P2": "now", "P3": "now", "P4": "now",
    }


def test_the_table_agrees_with_the_phase_each_skill_says_it_serves() -> None:
    for phase_id, entries in PHASE_SKILLS.items():
        primary = SKILLS / entries[0][0] / "SKILL.md"
        text = primary.read_text(encoding="utf-8").split("---", 2)[1]
        if phase_id != "P1":  # goals-discovery says "Phase one", not "P1"
            assert f"{phase_id} (" in text, f"{primary} does not say it is for {phase_id}"
    readme = (SKILLS / "README.md").read_text(encoding="utf-8")
    assert "`goals-test` | P1 criteria, P3/P4 checks" in readme


# --- (b) the text handoff names the skill with the real invocation ---------- #
@pytest.mark.parametrize("full", [False, True])
def test_claude_prompt_names_the_skill_near_the_top(tmp_path: Path, full: bool) -> None:
    plan = build_mode_a_plan(_snapshot(tmp_path, "P2"), "claude", full=full)

    line = (
        "Load the `goals:goals-plan` skill now (Skill tool) and follow it for this phase."
    )
    assert line in plan.prompt
    assert plan.prompt.index(line) < plan.prompt.index("Acceptance")
    assert plan.prompt.index(line) < plan.prompt.index("goals phase evidence")
    assert plan.prompt.index("Current phase: P2") < plan.prompt.index(line)
    assert "/goals-plan" not in plan.prompt


def test_claude_prompt_adds_the_second_skill_in_the_same_line(tmp_path: Path) -> None:
    prompt = build_mode_a_plan(_snapshot(tmp_path, "P3"), "claude", full=False).prompt

    assert (
        "Load the `goals:goals-build` skill now (Skill tool) and follow it for this phase. "
        "Also load `goals:goals-test` when you write the checks."
    ) in prompt


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_phase_one_asks_questions_only_for_an_unclear_goal(
    tmp_path: Path, agent: str, full: bool
) -> None:
    plan = build_mode_a_plan(_snapshot(tmp_path, "P1"), agent, full=full)
    invoke = plan.skills[0].invoke

    assert f"If the goal is open-ended or vague, load the `{invoke}` skill now" in plan.prompt
    assert f"Load the `{invoke}` skill now" not in plan.prompt  # never unconditionally
    assert "already says what to change and what the result should do" in plan.prompt
    assert "do not run `goals assess pain` or `goals assess want`" in plan.prompt


@pytest.mark.parametrize("full", [False, True])
def test_an_unwatched_clear_goal_is_still_told_to_get_the_yes(
    tmp_path: Path, monkeypatch, full: bool
) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    prompt = build_mode_a_plan(_snapshot(tmp_path, "P1"), "claude", full=full).prompt

    assert "cannot be accepted without the user's yes on record" in prompt
    assert "goals checkpoint record P1 alignment --kind understanding" in prompt
    assert "do not ask for a yes" not in prompt


def test_the_create_command_uses_the_same_condition() -> None:
    create = " ".join((REPO / "commands" / "create.md").read_text(encoding="utf-8").split())

    assert "If the goal is open-ended or vague, load the `goals:goals-discovery`" in create
    assert "already says what to change and what the result should do" in create
    assert "do not run `goals assess pain` or `goals assess want` in phase one" in create


def test_discovery_records_its_first_question_before_asking_it() -> None:
    skill = (SKILLS / "goals-discovery" / "SKILL.md").read_text(encoding="utf-8")
    first_step = skill.split("**1. Start from the pain", 1)[1].split("**2. ", 1)[0]

    assert "goals checkpoint record P1 question-1 --kind custom" in first_step
    assert "goals checkpoint record P1 alignment" not in first_step  # kept for the final yes
    assert "--status needs_user" in first_step
    assert first_step.index("Record it, then") < first_step.index("goals checkpoint record")


def test_codex_prompt_names_the_skill_and_its_file(tmp_path: Path) -> None:
    plan = build_mode_a_plan(_snapshot(tmp_path, "P4"), "codex", full=False)

    assert "Load the `$goals-review` skill now" in plan.prompt
    assert plan.skills[0].path in plan.prompt
    assert "goals:goals-review" not in plan.prompt  # that form is Claude Code's


def test_claude_invocation_uses_the_plugin_name(tmp_path: Path) -> None:
    plugin = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text())["name"]

    skills = build_mode_a_plan(_snapshot(tmp_path, "P2"), "claude").skills

    assert skills[0].invoke == f"{plugin}:goals-plan"


# --- (c) commands and skills never point at a skill that does not exist ----- #
PLUGIN_FORM = re.compile(r"(?<![\w-])/?goals:(goals-[a-z][a-z-]*)")
BARE_SLASH_FORM = re.compile(r"(?<![\w./:-])/goals-[a-z]")


def _doc_files() -> list[Path]:
    return sorted([*(REPO / "commands").glob("*.md"), *SKILLS.rglob("*.md")])


def test_every_plugin_skill_reference_names_a_skill_folder() -> None:
    bad, seen = [], 0
    for path in _doc_files():
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in PLUGIN_FORM.finditer(line):
                seen += 1
                if not (SKILLS / match.group(1) / "SKILL.md").is_file():
                    bad.append(f"{path.relative_to(REPO)}:{line_no}: {match.group(0)}")
    assert seen, "expected the commands to name skills with the real invocation"
    assert bad == []


def test_no_bare_slash_skill_names_remain() -> None:
    bad = [
        f"{path.relative_to(REPO)}:{line_no}: {line.strip()}"
        for path in _doc_files()
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if BARE_SLASH_FORM.search(line)
    ]
    assert bad == []


def test_the_phase_commands_tell_the_agent_to_load_each_workflow_skill() -> None:
    nxt = (REPO / "commands" / "next.md").read_text(encoding="utf-8")
    create = (REPO / "commands" / "create.md").read_text(encoding="utf-8")

    for name in ("goals-plan", "goals-build", "goals-test", "goals-review", "goals-ship"):
        assert f"`goals:{name}`" in nxt, f"next.md does not name goals:{name}"
    for name in ("goals-discovery", "goals-plan"):
        assert f"`goals:{name}`" in create, f"create.md does not name goals:{name}"
    for text in (nxt, create):
        assert "Skill tool" in text
        assert "goals-problem-solving" in text  # the old name still points at goals-plan
