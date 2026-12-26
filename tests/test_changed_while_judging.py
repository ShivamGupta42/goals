"""A verdict is only about what it judged: nothing that changes meanwhile may inherit it.

Checks and preconditions run commands that can take minutes, so another session (or the
command itself) can change the evidence or a precondition before the result is written.
Each test makes that change at one of those moments.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals import runtime
from goals.cli import app
from goals.models import Evidence, Verification
from goals.phase_workflows import record_phase_evidence
from goals.runtime import create_goal, load_active_snapshot

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (
        ["git", "init", "-q", "-b", "feature"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
    ):
        subprocess.run(cmd, cwd=repo, check=True)
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    create_goal("answer it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    return repo


def _ok(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _fails(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 1, result.output
    return result.output


def _evidence(command: str = "test -f README.md") -> Evidence:
    """One check per P2 criterion, under fixed ids so a replacement looks alike."""
    return Evidence(
        verifications=[
            Verification(verification_id=f"V-{n}", covers=f"P2.C{n}", command=command)
            for n in (1, 2)
        ]
    )


def _prove(repo: Path) -> None:
    record_phase_evidence(repo, "P2", _evidence())
    _ok("phase", "verify", "P2")


def _phase(repo: Path):
    return next(p for p in load_active_snapshot(repo).phases if p.phase_id == "P2")


def _while_running(monkeypatch, change) -> None:
    """Make ``change`` once, while the engine is running its next command."""
    real, done = runtime.run_check, []

    def run_check(*args, **kwargs):
        result = real(*args, **kwargs)
        if not done:
            done.append(True)
            change()
        return result

    monkeypatch.setattr(runtime, "run_check", run_check)


def test_evidence_replaced_while_a_precondition_runs_is_what_the_review_judges(
    repo: Path, monkeypatch
) -> None:
    _ok("assess", "precondition", "test -f README.md", "--for", "is it here?")
    _prove(repo)
    _while_running(monkeypatch, lambda: record_phase_evidence(repo, "P2", Evidence()))

    out = _fails("phase", "review", "P2")

    assert "P2.C1 has no valid verification" in out


def test_a_precondition_replaced_while_it_runs_does_not_pass_on_the_old_command(
    repo: Path, monkeypatch
) -> None:
    _ok("assess", "precondition", "test -f README.md", "--for", "is it here?")
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    _prove(repo)
    _while_running(
        monkeypatch,
        lambda: _ok(
            "assess", "precondition", "test -f missing.csv", "--for", "is it here?", "--id", pid
        ),
    )

    out = _fails("phase", "review", "P2")

    assert "cannot decide here: is it here?" in out and "has not passed" in out


def test_a_pass_recorded_after_the_evidence_changed_does_not_count(
    repo: Path, monkeypatch
) -> None:
    _prove(repo)
    real = runtime.review_phase

    def review_then_change(*args, **kwargs):
        result = real(*args, **kwargs)
        record_phase_evidence(repo, "P2", _evidence("false"))
        return result

    monkeypatch.setattr(runtime, "review_phase", review_then_change)

    out = _fails("phase", "review", "P2")

    assert "changed while it was being reviewed" in out
    assert _phase(repo).reviews == []
    assert "review must pass" in _fails("phase", "accept", "P2")


def test_results_of_checks_do_not_land_on_evidence_recorded_while_they_ran(
    repo: Path, monkeypatch
) -> None:
    record_phase_evidence(repo, "P2", _evidence())
    _while_running(monkeypatch, lambda: record_phase_evidence(repo, "P2", _evidence("false")))

    out = _fails("phase", "verify", "P2")

    assert "changed while the checks ran" in out
    assert [(v.command, v.ran, v.passed) for v in _phase(repo).evidence.verifications] == [
        ("false", False, False),
        ("false", False, False),
    ]


def test_an_accept_written_after_the_evidence_changed_does_not_count(
    repo: Path, monkeypatch
) -> None:
    _prove(repo)
    _ok("phase", "review", "P2")
    real = runtime.append_event

    def change_then_append(cwd, event, *, guard=None):
        record_phase_evidence(repo, "P2", _evidence("false"))
        return real(cwd, event, guard=guard)

    monkeypatch.setattr(runtime, "append_event", change_then_append)

    out = _fails("phase", "accept", "P2")

    assert "changed while it was being accepted" in out
    assert _phase(repo).status != "accepted"


def test_logs_without_the_binding_still_replay_as_before(repo: Path) -> None:
    _prove(repo)
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    log = next(repo.glob(".agent-workflow/goals/*/events.jsonl"))
    events = [json.loads(line) for line in log.read_text().splitlines()]
    for event in events:
        event["payload"].pop("proof_revision", None)
        event["payload"].get("gate_result", {}).pop("proof_revision", None)
    log.write_text("".join(json.dumps(event) + "\n" for event in events))

    phase = _phase(repo)

    assert (phase.status, [r.verdict for r in phase.reviews]) == ("accepted", ["pass"])


def test_a_phase_blocked_by_a_revision_runs_no_precondition(repo: Path, monkeypatch) -> None:
    _ok("assess", "precondition", "test -f README.md", "--for", "is it here?")
    _ok("assess", "revise", "--reason", "the user wants something else")
    ran = []
    monkeypatch.setattr(runtime, "run_check", lambda *args, **kwargs: ran.append(args))

    assert "Discovery was revised" in _fails("phase", "review", "P2")
    assert ran == []
