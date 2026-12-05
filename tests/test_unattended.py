"""GOALS_UNATTENDED: stricter proof rules for a run with nobody watching.

With the setting on, a phase review counts only engine-run, passing ``auto``
checks as coverage of an acceptance criterion (a manual, production or waived
check with a written reason no longer counts), and the first phase can't be
accepted without a user checkpoint closed on the person's recorded reply. With
the setting off, both behave exactly as before.
"""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals.checkpoint_workflows import record_checkpoint
from goals.cli import app
from goals.issues import analyze_goal_issues
from goals.models import (
    CheckpointKind,
    CheckpointStatus,
    Evidence,
    GateFactType,
    GateVerdict,
    Phase,
    PhaseStatus,
    Verification,
)
from goals.phase_workflows import (
    accept_phase,
    record_phase_evidence,
    review_phase_workflow,
    verify_phase_workflow,
)
from goals.runtime import create_goal, load_active_snapshot
from goals.storage import GoalsError

ENV = "GOALS_UNATTENDED"


def _git_repo(path: Path) -> Path:
    path.mkdir()
    for cmd in (
        ["git", "init", "-q", "-b", "feature"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
    ):
        subprocess.run(cmd, cwd=path, check=True)
    (path / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    repo = _git_repo(tmp_path / "repo")
    create_goal("ship it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def unattended(monkeypatch) -> None:
    monkeypatch.setenv(ENV, "1")


def _criteria(repo: Path, phase_index: int = 0) -> list[str]:
    phase = load_active_snapshot(repo).phases[phase_index]
    return [f"{phase.phase_id}.C{i}" for i in range(1, len(phase.acceptance_criteria) + 1)]


def _manual(covers: str, kind: str = "manual") -> Verification:
    return Verification(covers=covers, kind=kind, rationale="looked at it")


def _auto(covers: str) -> Verification:
    # A check that can fail: `true` no longer counts unattended (tests/test_empty_checks.py).
    return Verification(covers=covers, kind="auto", command="test -f README.md")


def _record(repo: Path, verifications: list[Verification], phase_id: str = "P1") -> None:
    record_phase_evidence(
        repo, phase_id, Evidence(acceptance_met=["done"], verifications=verifications)
    )


def _proven_by_auto_checks(repo: Path, phase_id: str = "P1") -> None:
    """Give the phase an engine-run, passing auto check per criterion and pass review."""
    _record(repo, [_auto(c) for c in _criteria(repo)], phase_id)
    assert verify_phase_workflow(repo, phase_id).passed
    assert review_phase_workflow(repo, phase_id).verdict == GateVerdict.PASS


def _say(cwd: Path, text: str) -> None:
    payload = json.dumps(
        {"hook_event_name": "UserPromptSubmit", "prompt": text, "cwd": str(cwd), "session_id": "s-1"}
    )
    result = CliRunner().invoke(app, ["hooks", "user-prompt"], input=payload)
    assert result.exit_code == 0 and result.stdout == ""


def _ask(repo: Path, phase_id: str = "P1") -> None:
    record_checkpoint(
        repo,
        phase_id,
        "alignment",
        kind=CheckpointKind.UNDERSTANDING,
        status=CheckpointStatus.NEEDS_USER,
        title="Does this match what you want to build?",
    )


# --------------------------------------------------------------------------- #
# (a) Review: only engine-run, passing auto checks cover a criterion
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind", ["manual", "production", "waived"])
def test_unattended_review_rejects_criteria_covered_only_by_reasoned_checks(
    repo: Path, unattended, kind: str
) -> None:
    _record(repo, [_manual(c, kind) for c in _criteria(repo)])

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS
    unverified = [f for f in result.findings if f.fact_type == GateFactType.CRITERION_UNVERIFIED]
    assert [f.ref for f in unverified] == _criteria(repo)
    message = unverified[0].message
    assert "GOALS_UNATTENDED" in message
    assert "auto check" in message
    assert "goals phase verify" in message
    assert "user checkpoint" in message


@pytest.mark.parametrize("kind", ["manual", "production", "waived"])
def test_attended_review_still_accepts_reasoned_checks(repo: Path, monkeypatch, kind: str) -> None:
    monkeypatch.delenv(ENV, raising=False)
    _record(repo, [_manual(c, kind) for c in _criteria(repo)])

    result = review_phase_workflow(repo, "P1")

    assert result.verdict == GateVerdict.PASS
    assert result.findings == []


def test_unattended_review_passes_with_an_engine_run_auto_check_per_criterion(
    repo: Path, unattended
) -> None:
    _proven_by_auto_checks(repo)


def test_unattended_review_names_only_the_criteria_without_an_auto_check(
    repo: Path, unattended
) -> None:
    first, *rest = _criteria(repo)
    _record(repo, [_auto(first), *(_manual(c) for c in rest)])
    verify_phase_workflow(repo, "P1")

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS
    refs = [f.ref for f in result.findings if f.fact_type == GateFactType.CRITERION_UNVERIFIED]
    assert refs == rest


def test_unattended_review_does_not_count_an_auto_check_that_never_ran(
    repo: Path, unattended
) -> None:
    _record(repo, [_auto(c) for c in _criteria(repo)])

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS


def test_unattended_goal_check_agrees_with_review(repo: Path, unattended) -> None:
    # `goals check` runs the same gate as a dry run; it must not call a phase
    # ready that review would then reject.
    _record(repo, [_manual(c) for c in _criteria(repo)])

    report = analyze_goal_issues(load_active_snapshot(repo))

    assert any(
        issue.area == "gate" and "P1 is not ready for review" in issue.summary
        for issue in report.issues
    )


# --------------------------------------------------------------------------- #
# (b) Accept of the first phase needs the person's recorded yes
# --------------------------------------------------------------------------- #
def test_unattended_first_phase_accept_refused_without_a_user_checkpoint(
    repo: Path, unattended
) -> None:
    _proven_by_auto_checks(repo)

    with pytest.raises(GoalsError, match="GOALS_UNATTENDED") as refused:
        accept_phase(repo, "P1")

    assert "recorded reply" in str(refused.value)
    assert load_active_snapshot(repo).phases[0].status != PhaseStatus.ACCEPTED


def test_unattended_first_phase_accept_refused_with_an_agent_closed_checkpoint(
    repo: Path, unattended
) -> None:
    # A checkpoint the agent closes on its own word is not the person's yes.
    record_checkpoint(repo, "P1", "self-check", status=CheckpointStatus.PASSED)
    _proven_by_auto_checks(repo)

    with pytest.raises(GoalsError, match="GOALS_UNATTENDED"):
        accept_phase(repo, "P1")


def test_unattended_first_phase_accept_refused_with_an_unverified_close(
    repo: Path, unattended
) -> None:
    _ask(repo)
    record_checkpoint(repo, "P1", "alignment", status=CheckpointStatus.PASSED, unverified=True)
    _proven_by_auto_checks(repo)

    with pytest.raises(GoalsError, match="GOALS_UNATTENDED"):
        accept_phase(repo, "P1")


def test_unattended_first_phase_accept_allowed_after_a_reply_closed_checkpoint(
    repo: Path, unattended
) -> None:
    _ask(repo)
    _say(repo, "Yes, that's what I want.")
    closed = record_checkpoint(repo, "P1", "alignment", status=CheckpointStatus.PASSED)
    assert closed.user_message_id and not closed.unverified
    _proven_by_auto_checks(repo)

    report = accept_phase(repo, "P1")

    assert report.snapshot.phases[0].status == PhaseStatus.ACCEPTED


def test_attended_first_phase_accept_needs_no_user_checkpoint(repo: Path, monkeypatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    _proven_by_auto_checks(repo)

    report = accept_phase(repo, "P1")

    assert report.snapshot.phases[0].status == PhaseStatus.ACCEPTED


def test_attended_first_phase_accept_allows_an_unverified_close(repo: Path, monkeypatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    _ask(repo)
    record_checkpoint(repo, "P1", "alignment", status=CheckpointStatus.PASSED, unverified=True)
    _proven_by_auto_checks(repo)

    report = accept_phase(repo, "P1")

    assert report.snapshot.phases[0].status == PhaseStatus.ACCEPTED


def test_unattended_rule_applies_to_the_first_phase_of_a_custom_design(
    tmp_path: Path, monkeypatch, unattended
) -> None:
    repo = _git_repo(tmp_path / "custom")
    create_goal(
        "custom loop",
        repo,
        workspace="in_place",
        phases=[
            Phase(phase_id="D1", title="Draft", goal="Draft it", acceptance_criteria=["drafted"]),
            Phase(phase_id="D2", title="Ship", goal="Ship it", acceptance_criteria=["shipped"]),
        ],
    )
    monkeypatch.chdir(repo)
    _proven_by_auto_checks(repo, "D1")

    with pytest.raises(GoalsError, match="GOALS_UNATTENDED"):
        accept_phase(repo, "D1")
