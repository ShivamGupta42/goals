"""Goals only shows sections it can fill, and shows what it knows.

``learnings``, ``blockers`` and ``risks`` stay on the goal (saved files and the
event log keep them), but nothing writes them today. So no rendered view may
carry an empty section for them. A goal file that does have content keeps
showing it. ``GOAL.md`` also prints the known gaps and open questions the goal
already holds.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from goals.issues import analyze_goal_issues, render_issue_report
from goals.mode_a import build_mode_a_plan
from goals.models import (
    Evidence,
    Event,
    EventType,
    GoalSnapshot,
    PhaseStatus,
    ProblemBreakdown,
    Subproblem,
    WorktreeLease,
)
from goals.portability import render_goal_markdown
from goals.runtime import default_phases
from goals.storage import EventStore

EMPTY_FIELD_WORDS = ("learnings", "blockers", "risks")


def make_snapshot(tmp_path: Path, **updates) -> GoalSnapshot:
    updates.setdefault("phases", default_phases("Ship onboarding cleanup"))
    return GoalSnapshot(
        goal_id="demo",
        objective="Ship onboarding cleanup",
        topology=WorktreeLease(
            base_repo=str(tmp_path),
            base_branch="main",
            worktree_path=str(tmp_path),
            branch="goal/demo",
        ),
        current_phase="P1",
        definition_of_done=["Onboarding has no dead steps."],
        **updates,
    )


def headings(text: str) -> list[str]:
    """Markdown heading lines, lower-cased, without the leading hashes."""
    return [
        re.sub(r"^#+\s*", "", line).strip().lower()
        for line in text.splitlines()
        if line.startswith("#")
    ]


def assert_no_empty_field_heading(text: str) -> None:
    for heading in headings(text):
        for word in EMPTY_FIELD_WORDS:
            assert word not in heading, f"empty section rendered: {heading!r}"


def prompts(tmp_path: Path, snapshot: GoalSnapshot) -> dict[str, str]:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    return {
        "default": build_mode_a_plan(snapshot, "claude", full=False).prompt,
        "full": build_mode_a_plan(snapshot, "claude", full=True).prompt,
    }


# --- empty fields render nothing --------------------------------------------


def test_agent_prompts_do_not_promise_learnings_when_there_are_none(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GOALS_HOME", str(tmp_path / "home"))
    for name, prompt in prompts(tmp_path, make_snapshot(tmp_path)).items():
        assert "learnings" not in prompt.lower(), name
        assert_no_empty_field_heading(prompt)


def test_goal_markdown_has_no_empty_blockers_risks_learnings(tmp_path: Path) -> None:
    text = render_goal_markdown(make_snapshot(tmp_path))
    assert_no_empty_field_heading(text)
    assert "open decisions" not in " ".join(headings(text))


def test_issue_report_has_no_empty_blockers_risks_learnings(tmp_path: Path) -> None:
    text = render_issue_report(analyze_goal_issues(make_snapshot(tmp_path)))
    assert_no_empty_field_heading(text)
    assert "blocker recorded" not in text.lower()
    assert "risk recorded" not in text.lower()


# --- old goals with content keep showing it ---------------------------------


def test_goal_with_content_still_shows_it(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GOALS_HOME", str(tmp_path / "home"))
    snapshot = make_snapshot(
        tmp_path,
        blockers=["Staging login is down."],
        risks=["The migration may lock the table."],
        learnings=["Seed data hides the empty-state bug."],
    )

    markdown = render_goal_markdown(snapshot)
    assert {"blockers", "risks", "learnings"} <= set(headings(markdown))
    assert "- Staging login is down." in markdown
    assert "- The migration may lock the table." in markdown
    assert "- Seed data hides the empty-state bug." in markdown

    report = render_issue_report(analyze_goal_issues(snapshot))
    assert "Blocker recorded: Staging login is down." in report
    assert "Risk recorded: The migration may lock the table." in report

    for name, prompt in prompts(tmp_path, snapshot).items():
        if name == "full":
            assert "learnings" in prompt.lower()


def test_old_goal_file_with_learnings_replays_and_renders(tmp_path: Path) -> None:
    """A goal saved by an older version (learning_captured in its log) still shows it."""
    created = make_snapshot(tmp_path, blockers=["Old blocker."], risks=["Old risk."])
    goal_dir = tmp_path / "goal"
    goal_dir.mkdir()
    store = EventStore(goal_dir)
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.GOAL_CREATED,
            payload={"snapshot": json.loads(created.model_dump_json())},
        )
    )
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.LEARNING_CAPTURED,
            payload={"learning": "Old learning."},
        )
    )

    markdown = render_goal_markdown(store.snapshot())

    assert "## Learnings\n- Old learning." in markdown
    assert "## Blockers\n- Old blocker." in markdown
    assert "## Risks\n- Old risk." in markdown


# --- GOAL.md prints what the goal already knows ------------------------------


def snapshot_with_gaps_and_questions(tmp_path: Path) -> GoalSnapshot:
    phases = default_phases("Ship onboarding cleanup")
    phases[0].status = PhaseStatus.ACCEPTED
    phases[0].evidence = Evidence(known_gaps=["No test covers the tablet layout."])
    phases[1].evidence = Evidence(
        known_gaps=["No test covers the tablet layout.", "Error copy is not reviewed."]
    )
    return make_snapshot(
        tmp_path,
        phases=phases,
        breakdowns=[
            ProblemBreakdown(
                problem="Users drop off at step three.",
                phase_id="P1",
                subproblems=[
                    Subproblem(
                        statement="Find the dead steps",
                        open_questions=["Which steps do users skip?", "Is step 3 required?"],
                    ),
                    Subproblem(
                        statement="Remove them",
                        open_questions=["Which steps do users skip?"],
                    ),
                ],
            )
        ],
    )


def test_goal_markdown_shows_known_gaps_and_open_questions(tmp_path: Path) -> None:
    text = render_goal_markdown(snapshot_with_gaps_and_questions(tmp_path))

    assert "## Known gaps" in text
    assert "## Open questions" in text
    assert "- P1: No test covers the tablet layout." in text
    assert "- P2: Error copy is not reviewed." in text
    assert "- Which steps do users skip?" in text
    assert "- Is step 3 required?" in text
    # Each question prints once even when two sub-problems ask it.
    assert text.count("Which steps do users skip?") == 1
    # The same gap recorded by two phases is listed once, under its first phase.
    assert text.count("No test covers the tablet layout.") == 1


def test_goal_markdown_omits_gap_and_question_sections_when_empty(tmp_path: Path) -> None:
    text = render_goal_markdown(make_snapshot(tmp_path))
    assert "known gaps" not in headings(text)
    assert "open questions" not in headings(text)


def test_goal_markdown_leaves_out_questions_from_replaced_breakdowns(tmp_path: Path) -> None:
    from goals.models import DiscoveryRevision

    snapshot = snapshot_with_gaps_and_questions(tmp_path)
    old = snapshot.breakdowns[0]
    snapshot.breakdowns.append(
        ProblemBreakdown(
            problem="Revised framing.",
            phase_id="P1",
            subproblems=[Subproblem(statement="New plan", open_questions=["Fresh question?"])],
        )
    )
    snapshot.discovery_revisions.append(
        DiscoveryRevision(
            reason="The first framing was wrong.",
            earlier_breakdowns=[old.breakdown_id],
        )
    )

    text = render_goal_markdown(snapshot)

    assert "- Fresh question?" in text
    assert "Which steps do users skip?" not in text
