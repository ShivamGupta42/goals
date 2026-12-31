"""The goal-level gates: a decision for research goals, a budget, preconditions, and `--adds`.

They hold from the second phase on (P2 in the default arc), because the first phase is
where the person says what they want. (Round 4 improvement plan.)
"""

from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals import runtime
from goals.agent_hooks import MAX_TOKENS_ENV, stop_payload
from goals.cli import app
from goals.gates import _proof_words
from goals.models import CheckpointStatus, Event, EventType, Evidence, Phase, UserMessage, Verification
from goals.runner.lock import hold_lock
from goals.runtime import active_goal_dir, append_event, create_goal, load_active_snapshot
from goals.storage import EventStore

runner = CliRunner()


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


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch) -> None:
    monkeypatch.delenv(MAX_TOKENS_ENV, raising=False)
    monkeypatch.delenv("GOALS_ENFORCE", raising=False)


@pytest.fixture
def new_repo(tmp_path: Path, monkeypatch) -> Path:
    """A goal made the way the CLI makes one, with nothing said about it yet."""
    repo = _git_repo(tmp_path / "repo")
    create_goal("answer it", repo, workspace="in_place", budget_required=True)
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def repo(new_repo: Path) -> Path:
    """The same, once it says what kind it is: a budget is still needed before execution."""
    _ok("assess", "kind", "build")
    return new_repo


@pytest.fixture
def old_repo(tmp_path: Path, monkeypatch) -> Path:
    """A goal stored by a Goals from before budgets."""
    repo = _git_repo(tmp_path / "old")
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


def _budget(tokens: str = "1000") -> None:
    _ok("assess", "budget", "--tokens", tokens, "--hours", "2", "--finish", "the report is written")


def _prove(repo: Path, phase_id: str) -> None:
    """Record and run one passing check for every criterion of the phase."""
    phase = next(p for p in load_active_snapshot(repo).phases if p.phase_id == phase_id)
    verifications = [
        {"covers": f"{phase_id}.C{number}", "kind": "auto", "command": "test -f README.md"}
        for number in range(1, len(phase.acceptance_criteria) + 1)
    ]
    path = repo / f"evidence-{phase_id}.json"
    path.write_text(json.dumps({"verifications": verifications}))
    _ok("phase", "evidence", phase_id, "--file", str(path))
    _ok("phase", "verify", phase_id)


def _phase(repo: Path, phase_id: str):
    return next(p for p in load_active_snapshot(repo).phases if p.phase_id == phase_id)


# --- 1. a research goal says which decision its answer supports ------------- #
def test_research_goal_without_a_decision_fails_the_p2_review(repo: Path) -> None:
    _budget()
    _ok("assess", "kind", "research")
    _prove(repo, "P2")

    out = _fails("phase", "review", "P2")

    assert 'goals assess decision "' in out


def test_research_goal_with_a_decision_passes(repo: Path) -> None:
    _budget()
    _ok("assess", "kind", "research")
    _ok("assess", "decision", "whether to replace module X")
    _prove(repo, "P2")

    assert "pass" in _ok("phase", "review", "P2")
    assert load_active_snapshot(repo).decision_at_stake == "whether to replace module X"


def test_build_goal_needs_no_decision(repo: Path) -> None:
    _budget()
    _prove(repo, "P2")

    _ok("phase", "review", "P2")

    assert load_active_snapshot(repo).kind == "build"


def test_decision_is_not_asked_for_in_the_first_phase(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _prove(repo, "P1")

    _ok("phase", "review", "P1")


def test_becoming_research_after_the_review_passed_blocks_accept(repo: Path) -> None:
    _budget()
    _prove(repo, "P2")
    _ok("phase", "review", "P2")
    _ok("assess", "kind", "research")

    out = _fails("phase", "accept", "P2")

    assert "goals assess decision" in out


def test_kind_and_decision_refuse_bad_input(repo: Path) -> None:
    assert "build, research" in _fails("assess", "kind", "art")
    assert "decision" in _fails("assess", "decision", "   ")
    assert load_active_snapshot(repo).decision_at_stake == ""


# --- 2. a budget before execution ------------------------------------------ #
@pytest.mark.parametrize("phase_id", ["P2", "P3"])
def test_new_goal_without_a_budget_is_refused(repo: Path, phase_id: str) -> None:
    _prove(repo, phase_id)

    out = _fails("phase", "review", phase_id)

    assert "goals assess budget --tokens" in out


def test_new_goal_with_a_budget_passes(repo: Path) -> None:
    _budget()
    _prove(repo, "P2")

    out = _ok("phase", "review", "P2")

    assert "no budget" not in out


def test_goals_start_makes_a_goal_that_needs_a_budget(tmp_path: Path, monkeypatch) -> None:
    repo = _git_repo(tmp_path / "started")
    monkeypatch.chdir(repo)

    _ok("start", "answer it", "--in-place", "--agent", "claude")

    assert load_active_snapshot(repo).budget_required


def test_goals_create_makes_a_goal_that_needs_a_budget(tmp_path: Path, monkeypatch) -> None:
    repo = _git_repo(tmp_path / "created")
    monkeypatch.chdir(repo)

    _ok("create", "answer it")

    assert load_active_snapshot(repo).budget_required


def test_accept_refuses_a_goal_with_no_budget(repo: Path, monkeypatch) -> None:
    _prove(repo, "P2")
    with _the_runs_lock(repo):  # a review that passed inside a run is not enough outside it
        monkeypatch.setenv("GOALS_IN_RUN", "1")
        _ok("phase", "review", "P2")
    monkeypatch.delenv("GOALS_IN_RUN")

    out = _fails("phase", "accept", "P2")

    assert "no budget" in out and _phase(repo, "P2").status != "accepted"


def test_goal_from_before_budgets_is_warned_not_refused(old_repo: Path) -> None:
    _prove(old_repo, "P2")

    out = _ok("phase", "review", "P2")

    assert "this goal has no budget" in out
    assert _phase(old_repo, "P2").reviews[-1].p2


def test_stored_state_without_the_new_fields_still_loads(old_repo: Path) -> None:
    log = next(old_repo.glob(".agent-workflow/goals/*/events.jsonl"))
    lines = log.read_text().splitlines()
    created = json.loads(lines[0])
    for field in ("kind", "decision_at_stake", "budget", "budget_required", "preconditions"):
        created["payload"]["snapshot"].pop(field, None)
    log.write_text("\n".join([json.dumps(created), *lines[1:]]) + "\n")

    snapshot = load_active_snapshot(old_repo)

    assert (snapshot.kind, snapshot.budget, snapshot.budget_required) == ("build", None, False)


@pytest.mark.parametrize(
    "args",
    [
        ["--tokens", "0", "--hours", "2", "--finish", "done"],
        ["--tokens", "10", "--hours", "0", "--finish", "done"],
        ["--tokens", "10", "--hours", "inf", "--finish", "done"],
        ["--tokens", "10", "--hours", "nan", "--finish", "done"],
        ["--tokens", "10", "--hours", "2", "--finish", "  "],
    ],
)
def test_budget_refuses_bad_numbers_and_a_blank_finish(repo: Path, args: list[str]) -> None:
    _fails("assess", "budget", *args)

    assert load_active_snapshot(repo).budget is None


@pytest.mark.parametrize("left_out", ["--tokens", "--hours", "--finish"])
def test_budget_needs_all_three_values(repo: Path, left_out: str) -> None:
    values = {"--tokens": "10", "--hours": "2", "--finish": "done"}
    values.pop(left_out)

    result = runner.invoke(app, ["assess", "budget", *[x for pair in values.items() for x in pair]])

    assert result.exit_code != 0
    assert load_active_snapshot(repo).budget is None


def _the_runs_lock(repo: Path):
    """The lock `goals run` holds on the goal while its sessions work."""
    return hold_lock(active_goal_dir(repo) / "runs", started_at="2026-01-01T00:00:00+00:00")


def test_a_step_of_goals_run_is_bounded_by_the_runs_own_caps(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("GOALS_IN_RUN", "1")
    _prove(repo, "P2")

    with _the_runs_lock(repo):
        _ok("phase", "review", "P2")


def test_the_in_run_mark_alone_does_not_waive_the_budget(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("GOALS_IN_RUN", "1")  # any shell can set it
    _prove(repo, "P2")

    assert "no budget" in _fails("phase", "review", "P2")


def test_a_live_run_does_not_waive_the_budget_for_another_shell(repo: Path) -> None:
    _prove(repo, "P2")

    with _the_runs_lock(repo):
        assert "no budget" in _fails("phase", "review", "P2")


def test_the_lock_a_dead_run_left_waives_nothing(repo: Path, monkeypatch) -> None:
    finished = subprocess.Popen(["true"])
    finished.wait()
    runs = active_goal_dir(repo) / "runs"
    runs.mkdir()
    (runs / "runner.lock").write_text(json.dumps(
        {"pid": finished.pid, "host": socket.gethostname(), "started_at": "x"}))
    monkeypatch.setenv("GOALS_IN_RUN", "1")
    _prove(repo, "P2")

    assert "no budget" in _fails("phase", "review", "P2")


# --- the Stop hook warns at 25% and 50% of the budget ----------------------- #
def _transcript(tmp_path: Path, tokens: int) -> str:
    path = tmp_path / "transcript.jsonl"
    path.write_text(
        json.dumps({"type": "assistant", "message": {"usage": {"output_tokens": tokens}}}) + "\n"
    )
    return str(path)


def _stop(repo: Path, tmp_path: Path, tokens: int, **kwargs) -> dict:
    out = stop_payload(repo, transcript_path=_transcript(tmp_path, tokens), **kwargs)
    return json.loads(out) if out else {}


def test_tokens_spent_before_the_budget_do_not_count(repo: Path, tmp_path: Path) -> None:
    # G7: a session already at 5M tokens takes on a goal with a 1M budget.
    _budget("1000000")

    assert _stop(repo, tmp_path, 5_000_000) == {}  # counted from here
    assert _stop(repo, tmp_path, 5_200_000) == {}
    quarter = _stop(repo, tmp_path, 5_250_000)["systemMessage"]
    assert "25%" in quarter and "250,000 of 1,000,000" in quarter
    assert "50%" in _stop(repo, tmp_path, 5_500_000)["systemMessage"]


def test_hook_warns_once_at_a_quarter_and_once_at_half(repo: Path, tmp_path: Path) -> None:
    _budget("1000")

    assert _stop(repo, tmp_path, 0) == {}  # the first stop that sees the budget
    assert _stop(repo, tmp_path, 100) == {}
    quarter = _stop(repo, tmp_path, 300)
    assert "25%" in quarter["systemMessage"] and "Still worth it?" in quarter["systemMessage"]
    assert "the report is written" in quarter["systemMessage"]
    assert "decision" not in quarter  # GOALS_ENFORCE is off: a warning never blocks
    assert _stop(repo, tmp_path, 400) == {}
    assert "50%" in _stop(repo, tmp_path, 600)["systemMessage"]
    assert _stop(repo, tmp_path, 700) == {}


def test_hook_that_jumps_past_both_marks_warns_once(repo: Path, tmp_path: Path) -> None:
    _budget("1000")
    _stop(repo, tmp_path, 0)

    assert "50%" in _stop(repo, tmp_path, 800)["systemMessage"]
    assert _stop(repo, tmp_path, 900) == {}


def test_a_new_budget_warns_again(repo: Path, tmp_path: Path) -> None:
    _budget("1000")
    _stop(repo, tmp_path, 0)
    _stop(repo, tmp_path, 300)
    _budget("2000")
    assert _stop(repo, tmp_path, 600) == {}  # a new budget counts from where it is first seen

    assert "25%" in _stop(repo, tmp_path, 1100)["systemMessage"]


def test_enforced_stop_blocks_and_carries_the_warning(repo: Path, tmp_path: Path) -> None:
    _budget("1000")
    _stop(repo, tmp_path, 0)

    payload = _stop(repo, tmp_path, 300, enforce=True)

    assert payload["decision"] == "block"
    assert "Still worth it?" in payload["reason"] and "Still worth it?" in payload["systemMessage"]


def test_the_agents_own_budget_never_releases_the_stop_gate(repo: Path, tmp_path: Path) -> None:
    _budget("1")  # the agent records this: it must not be able to switch blocking off

    for _ in range(2):
        assert _stop(repo, tmp_path, 10**9, enforce=True)["decision"] == "block"


def test_the_owners_token_cap_releases_the_stop_gate(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv(MAX_TOKENS_ENV, "1000")

    assert "decision" not in _stop(repo, tmp_path, 1500, enforce=True)


def test_env_token_ceiling_beats_the_budget(repo: Path, tmp_path: Path, monkeypatch) -> None:
    _budget("1000")
    monkeypatch.setenv(MAX_TOKENS_ENV, "5000")

    assert _stop(repo, tmp_path, 1500, enforce=True)["decision"] == "block"


def test_hook_is_silent_without_a_budget(repo: Path, tmp_path: Path) -> None:
    assert _stop(repo, tmp_path, 10**9) == {}


def test_hook_survives_a_damaged_warning_file(repo: Path, tmp_path: Path) -> None:
    _budget("1000")
    goal_dir = next(repo.glob(".agent-workflow/goals/*"))
    (goal_dir / "budget-warned.json").write_text("not json")

    assert _stop(repo, tmp_path, 300) == {}  # counted again from here
    assert "25%" in _stop(repo, tmp_path, 600)["systemMessage"]


# --- 3. preconditions: can the question be decided here? -------------------- #
def test_failing_precondition_blocks_the_p2_review(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the sales figures here?")
    _prove(repo, "P2")

    out = _fails("phase", "review", "P2")

    assert "cannot decide here: are the sales figures here?" in out
    assert "test -f missing.csv" in out


def test_passing_precondition_is_recorded_on_the_phase(repo: Path) -> None:
    _budget()
    (repo / "present.csv").write_text("a\n")
    _ok("assess", "precondition", "test -f present.csv", "--for", "are the figures here?")
    _prove(repo, "P2")

    _ok("phase", "review", "P2")

    precondition = load_active_snapshot(repo).preconditions[0]
    assert [
        (r.precondition_id, r.passed, r.exit_code, len(r.output_sha256))
        for r in _phase(repo, "P2").precondition_results
    ] == [(precondition.precondition_id, True, 0, 64)]


def test_a_later_failure_replaces_the_recorded_pass(repo: Path) -> None:
    _budget()
    (repo / "present.csv").write_text("a\n")
    _ok("assess", "precondition", "test -f present.csv", "--for", "are the figures here?")
    _prove(repo, "P2")
    _ok("phase", "review", "P2")
    (repo / "present.csv").unlink()

    out = _fails("phase", "review", "P2")

    assert out.count("cannot decide here") == 1
    assert [r.passed for r in _phase(repo, "P2").precondition_results] == [False]
    assert len(_phase(repo, "P2").evidence.verifications) == 2  # only the phase's own checks


@pytest.mark.parametrize("ending", ["", "; false"], ids=["passes", "fails"])
def test_nothing_a_precondition_runs_or_prints_is_kept_or_exported(repo: Path, ending: str) -> None:
    _budget()
    # The secret is in the command and, spelled another way, only in what it prints.
    command = f"test -f README.md && echo SECRET-XYZ && printf 'PRINTED-%s' ONLY{ending}"
    _ok("assess", "precondition", command, "--for", "does the source answer?")
    _prove(repo, "P2")
    runner.invoke(app, ["phase", "review", "P2"])

    events = next(repo.glob(".agent-workflow/goals/*/events.jsonl")).read_text().splitlines()
    checked = [e for e in events if json.loads(e)["event_type"] == "preconditions_checked"]
    assert checked and "SECRET-XYZ" not in checked[0]
    assert "PRINTED-ONLY" not in "".join(events)
    phase = _phase(repo, "P2")
    kept = phase.evidence.model_dump_json() + "".join(
        r.model_dump_json() for r in phase.precondition_results
    )
    assert phase.precondition_results and "SECRET-XYZ" not in kept
    for exported in (repo / ".goals").iterdir():
        text = exported.read_text()
        assert "SECRET-XYZ" not in text and "PRINTED-ONLY" not in text, exported.name


def test_an_agent_cannot_write_a_precondition_result(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f missing.csv", "--for", "is it here?")
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    path = repo / "evidence.json"
    forged = {"precondition_id": pid, "passed": True}
    path.write_text(json.dumps({"precondition_results": [forged]}))

    assert "precondition_results" in _fails("phase", "evidence", "P2", "--file", str(path))


def test_precondition_added_after_the_review_blocks_accept(repo: Path) -> None:
    _budget()
    _prove(repo, "P2")
    _ok("phase", "review", "P2")
    _ok("assess", "precondition", "test -f README.md", "--for", "is there a readme?")

    out = _fails("phase", "accept", "P2")

    assert "is there a readme?" in out and "goals phase review P2" in out


def test_replacing_a_precondition_needs_a_new_review(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f README.md", "--for", "is it here?")
    _prove(repo, "P2")
    _ok("phase", "review", "P2")
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    _ok("assess", "precondition", "test -d .", "--for", "is it here?", "--id", pid)

    _fails("phase", "accept", "P2")
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")

    assert [p.command for p in load_active_snapshot(repo).preconditions] == ["test -d ."]


def test_precondition_refuses_bad_input(repo: Path) -> None:
    _fails("assess", "precondition", "  ", "--for", "a question")
    _fails("assess", "precondition", "true", "--for", "  ")
    assert "Unknown precondition id" in _fails(
        "assess", "precondition", "test -f x", "--for", "q", "--id", "PC-none"
    )
    assert load_active_snapshot(repo).preconditions == []


def test_first_phase_review_does_not_run_preconditions(repo: Path) -> None:
    _ok("assess", "precondition", "test -f missing.csv", "--for", "is it here?")
    _prove(repo, "P1")

    _ok("phase", "review", "P1")


def test_precondition_that_times_out_fails(repo: Path, monkeypatch) -> None:
    _budget()
    _ok("assess", "precondition", "sleep 5", "--for", "does the source answer?")
    _prove(repo, "P2")
    monkeypatch.setattr(runtime, "CHECK_TIMEOUT_SECONDS", 1)

    out = _fails("phase", "review", "P2")

    assert "cannot decide here" in out and "it timed out or could not start" in out


# --- 4. what a task adds to existing answers -------------------------------- #
def _task(*extra: str) -> None:
    _ok(
        "assess", "breakdown", "--phase", "P2", "--problem", "is module X sound?",
        "--subproblem", "error handling | read the handlers | ", *extra,
    )  # fmt: skip


def test_research_task_without_adds_gives_one_note_and_does_not_block(repo: Path) -> None:
    _budget()
    _ok("assess", "kind", "research")
    _ok("assess", "decision", "whether to replace module X")
    _task()
    _prove(repo, "P2")

    out = _ok("phase", "review", "P2")

    assert out.count("--adds") == 1 and "error handling" in out
    assert len(_phase(repo, "P2").reviews[-1].p2) == 1


def test_research_task_with_adds_gives_no_note(repo: Path) -> None:
    _budget()
    _ok("assess", "kind", "research")
    _ok("assess", "decision", "whether to replace module X")
    _task("--adds", "the notes list the handlers but not what they swallow")
    _prove(repo, "P2")

    _ok("phase", "review", "P2")

    assert _phase(repo, "P2").reviews[-1].p2 == []
    assert load_active_snapshot(repo).breakdowns[0].subproblems[0].adds.startswith("the notes")


def test_build_goal_tasks_need_no_adds(repo: Path) -> None:
    _budget()
    _task()
    _prove(repo, "P2")

    _ok("phase", "review", "P2")

    assert _phase(repo, "P2").reviews[-1].p2 == []


def test_adds_refuses_more_values_than_subproblems(repo: Path) -> None:
    out = _fails(
        "assess", "breakdown", "--problem", "p", "--subproblem", "a | t",
        "--adds", "x", "--adds", "y",
    )  # fmt: skip
    assert "--adds" in out
    assert "--adds" in _fails("assess", "breakdown", '{"problem": "p"}', "--adds", "x")
    assert load_active_snapshot(repo).breakdowns == []


def test_an_open_checkpoint_does_not_hide_that_the_question_cannot_be_decided(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the figures here?")
    _ok("checkpoint", "record", "P2", "look", "--status", "needs_user", "--title", "Look?")
    _prove(repo, "P2")

    out = _fails("phase", "review", "P2")

    assert "needs_human" in out and "cannot decide here: are the figures here?" in out


#: The finding types a Goals from before these gates knows. It refuses to load a goal
#: whose review lists any other under `findings`, but drops a field it does not know.
_FIRST_FACT_TYPES = {
    "no_evidence", "acceptance_not_met", "ambiguous", "verification_unrunnable",
    "check_failed", "no_passing_check", "missing_falsifier", "criterion_unverified",
}  # fmt: skip


def test_an_older_goals_can_still_load_a_review_with_the_new_findings(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the figures here?")
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": []}))
    _ok("phase", "evidence", "P2", "--file", str(path))

    out = _fails("phase", "review", "P2")

    log = next(repo.glob(".agent-workflow/goals/*/events.jsonl"))
    saved = json.loads(log.read_text().splitlines()[-1])["payload"]["gate_result"]
    assert {f["fact_type"] for f in saved["findings"]} <= _FIRST_FACT_TYPES
    assert {f["fact_type"] for f in saved["added_findings"]} == {
        "no_decision", "no_budget", "precondition_failed",
    }  # fmt: skip
    for shown in ("goals assess decision", "goals assess budget", "cannot decide here", "P2.C1"):
        assert shown in out


# --- the gates cannot be talked round -------------------------------------- #
@pytest.mark.parametrize(
    "command", ["true", "exit 0", ":", "test -f missing.csv || true", "echo ok"]
)
def test_a_precondition_cannot_be_swapped_for_one_that_cannot_fail(
    repo: Path, command: str
) -> None:
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the figures here?")
    (precondition,) = load_active_snapshot(repo).preconditions

    out = _fails(
        "assess", "precondition", command, "--for", "are the figures here?",
        "--id", precondition.precondition_id,
    )

    assert "always succeeds" in out
    assert load_active_snapshot(repo).preconditions == [precondition]


@pytest.mark.parametrize(
    "command",
    [
        "cat missing.csv | head -1",
        "cat missing#1.csv | head -1",
        "[ $# -eq 0 ] && cat missing.csv | head -1",
        "ls missing.csv |& cat",
        "cat missing.csv | grep x | head -1",
    ],
)
def test_a_pipe_with_a_failing_part_fails_as_a_precondition(repo: Path, command: str) -> None:
    # A pipeline exits with its last command's code, so without pipefail this passes with no
    # such file (G3). Goals runs preconditions under bash with pipefail; nothing is parsed.
    _budget()
    _ok("assess", "precondition", command, "--for", "are the figures here?")
    _prove(repo, "P2")

    out = _fails("phase", "review", "P2")

    assert "cannot decide here: are the figures here?" in out


def test_a_pipe_whose_parts_all_pass_still_passes(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "cat README.md | head -1", "--for", "is it here?")
    _prove(repo, "P2")

    _ok("phase", "review", "P2")


def _big(repo: Path) -> None:
    (repo / "big.csv").write_text("a,b\n" * 500_000)  # 2 MB, far past a pipe's buffer


@pytest.mark.parametrize("command", ["cat big.csv | head -1", "false | cat big.csv | head -1"])
def test_a_pipe_cut_short_fails_and_says_how_to_write_it(repo: Path, command: str) -> None:
    # `head` stops reading after one line, so `cat` dies of SIGPIPE (141), and under pipefail
    # the pipe fails. Taking 141 as a pass would hide `false` on its left (1, 141, 0).
    _big(repo)
    _budget()
    _ok("assess", "precondition", command, "--for", "are the figures here?")
    _prove(repo, "P2")

    out = _fails("phase", "review", "P2")

    (line,) = [line for line in out.splitlines() if "cannot decide here" in line]
    assert "exit code 141" in line and "SIGPIPE" in line and "head -1 big.csv" in line


def test_a_precondition_that_cuts_nothing_short_passes(repo: Path) -> None:
    _big(repo)
    _budget()
    _ok("assess", "precondition", "head -1 big.csv", "--for", "are the figures here?")
    _prove(repo, "P2")

    _ok("phase", "review", "P2")


@pytest.mark.parametrize(
    "command",
    ["set +o pipefail; cat missing.csv | head -1", "shopt -u -o pipefail; cat x | head -1"],
)
def test_a_precondition_that_touches_pipefail_is_refused(repo: Path, command: str) -> None:
    out = _fails("assess", "precondition", command, "--for", "are the figures here?")

    assert "pipefail" in out and "can only weaken" in out
    assert load_active_snapshot(repo).preconditions == []


def test_preconditions_fail_closed_without_bash(repo: Path, monkeypatch) -> None:
    _budget()
    _ok("assess", "precondition", "test -f README.md", "--for", "is it here?")
    _prove(repo, "P2")
    real = runtime.shutil.which
    monkeypatch.setattr(runtime.shutil, "which", lambda name, *a, **k: (
        None if name == "bash" else real(name, *a, **k)))  # fmt: skip

    out = _fails("phase", "review", "P2")

    assert "no `bash` was found" in out
    assert _phase(repo, "P2").reviews == []  # nothing was judged, no attempt used


@pytest.mark.parametrize(
    "command", ["grep -q 'a|b' README.md || test -f README.md", "test -f a.csv || test -f README.md"]
)
def test_a_bar_that_is_no_pipe_is_taken(repo: Path, command: str) -> None:
    _ok("assess", "precondition", command, "--for", "is it here?")


def _replace_a_failing_precondition(repo: Path) -> str:
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the figures here?")
    _prove(repo, "P2")
    _fails("phase", "review", "P2")
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    _ok("assess", "precondition", "test -d .", "--for", "are the figures here?", "--id", pid)
    return pid


def test_a_replaced_precondition_is_shown_in_the_review(repo: Path) -> None:
    _budget()
    pid = _replace_a_failing_precondition(repo)

    out = _ok("phase", "review", "P2")

    old = runtime.text_sha256("test -f missing.csv")[:12]
    (line,) = [line for line in out.splitlines() if "was replaced" in line]
    assert pid in line and old in line and "failed with exit code 1 in P2" in line


def test_the_failing_command_stays_named_after_many_swaps(repo: Path) -> None:
    _budget()
    pid = _replace_a_failing_precondition(repo)
    for command in ("(true)", "sh -c true", "! false", "test 1 = 1", "ls", "test -d ."):
        _ok("assess", "precondition", command, "--for", "are the figures here?", "--id", pid)

    out = _ok("phase", "review", "P2")

    old = runtime.text_sha256("test -f missing.csv")[:12]
    (line,) = [line for line in out.splitlines() if "was replaced" in line]
    assert f'sha256 {old} (for "are the figures here?"; last failed with exit code 1 in P2)' in line
    assert "that never ran" in line


def test_a_failing_command_is_never_hidden_behind_passing_ones(repo: Path) -> None:
    _budget()
    _prove(repo, "P2")
    passing = ["test -f README.md", "test -d .", "test -e README.md", "test -r README.md",
               "test -s README.md", "test -d .git"]  # fmt: skip
    _ok("assess", "precondition", passing[0], "--for", "are the figures here?")
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    for command in [*passing[1:], "test -f missing.csv", "ls"]:
        runner.invoke(app, ["phase", "review", "P2"])  # runs the command on record now
        _ok("assess", "precondition", command, "--for", "are the figures here?", "--id", pid)

    out = _ok("phase", "review", "P2")

    old = runtime.text_sha256("test -f missing.csv")[:12]
    (line,) = [line for line in out.splitlines() if "was replaced" in line]
    assert f'sha256 {old} (for "are the figures here?"; last failed with exit code 1 in P2)' in line
    assert "2 more that ran, 0 of which failed" in line


def test_a_changed_question_counts_as_a_replacement(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the figures here?")
    _prove(repo, "P2")
    _fails("phase", "review", "P2")
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    _ok("assess", "precondition", "test -f missing.csv", "--for", "is anything here?", "--id", pid)

    out = _fails("phase", "review", "P2")

    old = runtime.text_sha256("test -f missing.csv")[:12]
    (line,) = [line for line in out.splitlines() if "was replaced" in line]
    assert '(now for "is anything here?")' in line
    assert f'sha256 {old} (for "are the figures here?"; last failed with exit code 1 in P2)' in line


def test_a_replaced_precondition_is_shown_by_goals_finish(repo: Path) -> None:
    _budget()
    pid = _replace_a_failing_precondition(repo)
    for phase_id in ("P1", "P2", "P3", "P4"):
        _prove(repo, phase_id)
        _ok("phase", "review", phase_id)
        _ok("phase", "accept", phase_id)

    out = _ok("finish")

    old = runtime.text_sha256("test -f missing.csv")[:12]
    (line,) = [line for line in out.splitlines() if "was replaced" in line]
    assert pid in line and old in line and "failed with exit code 1" in line


def test_a_replaced_precondition_is_shown_by_goals_check_and_brief(repo: Path) -> None:
    _budget()
    pid = _replace_a_failing_precondition(repo)
    log = EventStore(active_goal_dir(repo))
    before = log.read_events()

    old = runtime.text_sha256("test -f missing.csv")[:12]
    for command in ("check", "brief"):
        out = _ok(command)
        (line,) = [line for line in out.splitlines() if "was replaced" in line]
        assert line.startswith("- Note: ") and pid in line and old in line
        assert "failed with exit code 1 in P2" in line
    assert log.read_events() == before  # nothing is run or recorded to show it


def test_a_replaced_question_is_shown_as_escapes(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f missing.csv", "--for", "old\x1b[2K question")
    _prove(repo, "P2")
    _fails("phase", "review", "P2")  # runs it, so the note quotes its question
    pid = load_active_snapshot(repo).preconditions[0].precondition_id
    _ok("assess", "precondition", "test -d .", "--for", "new\x1b[2K question", "--id", pid)

    for command in ("check", "brief"):
        out = runner.invoke(app, [command], color=True).output  # keep what a terminal gets
        (line,) = [line for line in out.split("\n") if "was replaced" in line]
        assert "\x1b" not in line
        assert r'(now for "new\x1b[2K question")' in line
        assert r'(for "old\x1b[2K question"; ' in line


def _say(repo: Path, text: str) -> None:
    """A reply of the user's, as the host's hook records one."""
    message = UserMessage(text=text, session_id="s")
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.USER_MESSAGE_RECORDED,
        actor="user-prompt-hook", payload={"message": message.model_dump()}))


def _users_yes_to_change_the_kind(repo: Path) -> None:
    _ok("checkpoint", "record", "P1", "change-kind", "--kind", "approval",
        "--status", "needs_user")
    _say(repo, "yes, just build it")
    _ok("checkpoint", "record", "P1", "change-kind", "--status", "passed")


def test_a_research_goal_cannot_be_relabelled_to_dodge_the_decision(repo: Path) -> None:
    _budget()
    _ok("assess", "kind", "research")
    _prove(repo, "P2")
    _fails("phase", "review", "P2")

    out = _fails("assess", "kind", "build")

    assert "change-kind" in out and "needs_user" in out
    assert load_active_snapshot(repo).kind == "research"
    assert "goals assess decision" in _fails("phase", "review", "P2")


def test_a_goal_with_a_decision_on_record_cannot_be_called_build_either(new_repo: Path) -> None:
    _ok("assess", "decision", "whether to replace module X")

    assert "change-kind" in _fails("assess", "kind", "build")


def test_the_users_yes_lets_a_research_goal_become_a_build_goal(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _users_yes_to_change_the_kind(repo)

    _ok("assess", "kind", "build")

    assert load_active_snapshot(repo).kind == "build"


def test_one_yes_covers_one_change_of_kind(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _users_yes_to_change_the_kind(repo)
    _ok("assess", "kind", "build")
    _ok("assess", "kind", "research")

    assert "change-kind" in _fails("assess", "kind", "build")
    # Closing the old, answered question again is not a new answer.
    _ok("checkpoint", "record", "P1", "change-kind", "--status", "passed")
    assert "change-kind" in _fails("assess", "kind", "build")


def test_an_old_yes_on_another_phase_does_not_turn_research_into_build(repo: Path) -> None:
    # G4: one asked_at was kept for change-kind across phases, so closing P1's old question
    # again, after the user said no on P2, looked like a new answer.
    _ok("assess", "kind", "research")
    _users_yes_to_change_the_kind(repo)
    _ok("assess", "kind", "build")
    _ok("assess", "kind", "research")
    _ok("checkpoint", "record", "P2", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    _say(repo, "no, keep it research")

    _ok("checkpoint", "record", "P1", "change-kind", "--status", "passed")

    assert "change-kind" in _fails("assess", "kind", "build")
    assert load_active_snapshot(repo).kind == "research"


def test_a_question_on_p2_does_not_validate_a_close_on_p1(repo: Path) -> None:
    # The yes to P1's question came before the goal became research again; P2's question
    # is the one that counts now, and the user has not said yes to it.
    _ok("assess", "kind", "research")
    _ok("checkpoint", "record", "P1", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    _say(repo, "yes, just build it")
    _ok("assess", "kind", "research")
    _ok("checkpoint", "record", "P2", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip

    _ok("checkpoint", "record", "P1", "change-kind", "--status", "passed")

    assert "change-kind" in _fails("assess", "kind", "build")


def test_an_old_yes_never_used_for_a_change_does_not_count_later(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _users_yes_to_change_the_kind(repo)  # closed on the user's yes, but never used
    _ok("assess", "decision", "whether to replace module X")  # the goal is research again
    _ok("checkpoint", "record", "P2", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip

    _ok("checkpoint", "record", "P1", "change-kind", "--status", "passed")

    assert "change-kind" in _fails("assess", "kind", "build")


def test_a_later_question_supersedes_an_unused_yes_on_another_phase(repo: Path) -> None:
    # Only the latest change-kind question, whatever its phase, can be answered.
    _ok("assess", "kind", "research")
    _users_yes_to_change_the_kind(repo)  # P1: closed on a yes, never used for a change
    _ok("checkpoint", "record", "P2", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    _say(repo, "no, keep it research")

    _ok("checkpoint", "record", "P1", "change-kind", "--status", "passed")

    assert "change-kind" in _fails("assess", "kind", "build")


def test_an_edit_of_a_superseded_question_does_not_revive_it(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _ok("checkpoint", "record", "P1", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    _say(repo, "yes, just build it")
    first = load_active_snapshot(repo).user_messages[-1].message_id
    _ok("checkpoint", "record", "P2", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    _say(repo, "no, keep it research")
    _ok("checkpoint", "record", "P1", "change-kind", "--summary", "reworded")  # an edit

    runner.invoke(app, ["checkpoint", "record", "P1", "change-kind", "--status", "passed",
                        "--user-message", first])  # fmt: skip

    assert "change-kind" in _fails("assess", "kind", "build")


def test_a_waived_question_cannot_be_closed_as_a_yes_afterwards(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _ok("checkpoint", "record", "P1", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    _say(repo, "hmm")
    _ok("checkpoint", "waive", "P1", "change-kind", "--reason", "the user did not say yes")

    runner.invoke(app, ["checkpoint", "record", "P1", "change-kind", "--status", "passed"])

    assert "change-kind" in _fails("assess", "kind", "build")


def test_a_reply_recorded_before_the_question_does_not_count(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _say(repo, "yes")
    early = load_active_snapshot(repo).user_messages[-1].message_id
    _ok("checkpoint", "record", "P2", "change-kind", "--kind", "approval",
        "--status", "needs_user")  # fmt: skip
    # A close written straight into the log (an older Goals, or by hand) citing that reply.
    asked = next(c for c in _phase(repo, "P2").checkpoints if c.checkpoint_id == "change-kind")
    closed = asked.model_copy(update={"status": CheckpointStatus.PASSED, "user_message_id": early,
                                      "asked_at": "", "needs_user": False})  # fmt: skip
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id,
        event_type=EventType.PHASE_CHECKPOINT_RECORDED,
        payload={"phase_id": "P2", "checkpoint": closed.model_dump()}))  # fmt: skip

    assert "change-kind" in _fails("assess", "kind", "build")


def test_the_agent_cannot_say_yes_to_the_change_itself(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _ok("checkpoint", "record", "P1", "change-kind", "--kind", "custom", "--status", "passed")

    assert "change-kind" in _fails("assess", "kind", "build")


def test_a_new_goal_says_its_kind_before_p2(new_repo: Path) -> None:
    _budget()
    _prove(new_repo, "P2")

    out = _fails("phase", "review", "P2")

    assert "goals assess kind build" in out and "goals assess kind research" in out
    _ok("assess", "kind", "build")
    _ok("phase", "review", "P2")


def test_a_goal_from_before_budgets_need_not_say_its_kind(old_repo: Path) -> None:
    _prove(old_repo, "P2")

    assert "goals assess kind" not in _ok("phase", "review", "P2")


def test_check_says_what_the_goal_still_lacks(new_repo: Path) -> None:
    _ok("assess", "decision", "whether to replace module X")
    _ok("assess", "precondition", "test -f missing.csv", "--for", "are the figures here?")
    _prove(new_repo, "P2")

    out = _ok("check")

    for lack in ("goals assess kind", "goals assess budget", "are the figures here?"):
        assert lack in out


def test_check_says_a_research_goal_still_needs_its_decision(repo: Path) -> None:
    _ok("assess", "kind", "research")
    _prove(repo, "P2")

    assert "goals assess decision" in _ok("check")


def test_check_keeps_quiet_about_a_precondition_that_passed_earlier(repo: Path) -> None:
    _budget()
    _ok("assess", "precondition", "test -f README.md", "--for", "is the project here?")
    _prove(repo, "P2")
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")

    assert "is the project here?" not in _ok("check")


def test_check_says_nothing_of_these_in_the_first_phase(new_repo: Path) -> None:
    assert "goals assess budget" not in _ok("check")


def _review_with(repo: Path, kinds: list[str]) -> str:
    """The passing review of P1, whose criteria are covered by checks of these kinds in turn."""
    checks = [
        {"covers": f"P1.C{number}", "kind": kind,
         **({"command": "test -f README.md"} if kind == "auto" else {"rationale": "looked at it"})}
        for number, kind in enumerate(kinds, start=1)
    ]
    path = repo / "evidence-kinds.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", "P1", "--file", str(path))
    if "auto" in kinds:
        _ok("phase", "verify", "P1")
    return " ".join(_ok("phase", "review", "P1").split())


def test_a_review_says_which_criteria_no_check_proved(repo: Path) -> None:
    count = len(_phase(repo, "P1").acceptance_criteria)
    assert count > 1
    executed = _review_with(repo, ["auto"] * count)
    names = ", ".join(f"P1.C{number}" for number in range(1, count + 1))

    by_hand = _review_with(repo, ["manual"] * count)
    mixed = _review_with(repo, ["auto"] * (count - 1) + ["waived"])

    assert "Evidence is verified by executed checks." in executed
    assert f"No criterion has an executed check: each rests on a written reason ({names})." in by_hand
    assert (
        "Evidence is verified by executed checks, except for criteria that rest on a written "
        f"reason only (P1.C{count})." in mixed
    )


@pytest.mark.parametrize(
    ("criteria", "checks", "words"),
    [
        # A check can name the criterion by its words, with blanks around them.
        (["it runs"], [("auto", " it runs ", "test -f x")],
         "Evidence is verified by executed checks."),
        # One that proves an assumption was executed, but proves no criterion.
        (["it runs"], [("auto", "A-1", "test -f x"), ("manual", "P2.C1", "")],
         "No criterion has an executed check: each rests on a written reason (P2.C1)."),
        # One that only asks Goals about the goal proves nothing.
        (["it runs"], [("auto", "P2.C1", "goals status"), ("manual", "P2.C1", "")],
         "No criterion has an executed check: each rests on a written reason (P2.C1)."),
        ([], [("auto", "all of it", "goals status"), ("manual", "all of it", "")],
         "No executed check counts: the evidence rests on a written reason."),
        ([], [("auto", "all of it", "test -f x")], "Evidence is verified by executed checks."),
    ],
)
def test_the_words_of_a_passing_review_are_true(criteria, checks, words) -> None:
    phase = Phase(phase_id="P2", title="Inspect", goal="look", acceptance_criteria=criteria)
    evidence = Evidence(verifications=[
        Verification(covers=covers, kind=kind, command=command, ran=True, passed=True)
        if kind == "auto" else Verification(covers=covers, kind=kind, rationale="looked at it")
        for kind, covers, command in checks
    ])

    assert _proof_words(phase, evidence, unattended=False) == words


def test_a_failed_precondition_is_shown_as_escapes(repo: Path) -> None:
    """An agent writes the question and the command; the person reads them in a terminal."""
    _budget()
    _ok("assess", "precondition", "test -f 'missing\x1b[2K.csv'", "--for", "here?\x1b[1A\x1b[2K")
    _prove(repo, "P2")

    review = _fails("phase", "review", "P2")
    check = runner.invoke(app, ["check"]).output

    for shown in (review, check):
        assert "\x1b" not in shown
        assert "cannot decide here: here?\\x1b[1A\\x1b[2K The precondition" in " ".join(shown.split())
        assert "missing\\x1b[2K.csv" in shown
