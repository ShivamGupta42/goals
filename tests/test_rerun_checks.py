"""Recorded checks are run again before a goal can finish, whatever the agent declared.

A stale proof is found only for a file the agent named with ``--input``. Running every
recorded check again at the end does not depend on the agent naming anything.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from goals import cli, runtime
from goals.audit import build_audit_report
from goals.cli import app
from goals.gates import SkippedCheck, check_names, rerun_findings
from goals.models import (
    CheckpointStatus,
    Event,
    EventType,
    GateResult,
    GateVerdict,
    UserMessage,
)
from goals.proof_inputs import READ_ONLY_COMMANDS, reads_goal_state
from goals.runner.lock import hold_lock
from goals.runtime import active_goal_dir, append_event, create_goal, load_active_snapshot
from goals.storage import EventStore
from goals.workflows import check_workflow

runner = CliRunner()

CRITERIA = {"P1": 3, "P2": 2, "P3": 3, "P4": 3}
PLAIN = "test -f README.md"
ON_DATA = "grep -qx 1 data.csv"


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
    (repo / "data.csv").write_text("1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    create_goal("answer it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    return repo


def _run(*args: str):
    return runner.invoke(app, list(args))


def _ok(*args: str) -> str:
    result = _run(*args)
    assert result.exit_code == 0, result.output
    return result.output


def _fails(*args: str) -> str:
    result = _run(*args)
    assert result.exit_code == 1, result.output
    return result.output


def _record(repo: Path, phase_id: str, command: str, **extra) -> None:
    checks = [
        {"covers": f"{phase_id}.C{n}", "kind": "auto", "command": command, **extra}
        for n in range(1, CRITERIA[phase_id] + 1)
    ]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", phase_id, "--file", str(path))


def _accept(repo: Path, phase_id: str, command: str = PLAIN) -> None:
    _record(repo, phase_id, command)
    _ok("phase", "verify", phase_id)
    _ok("phase", "review", phase_id)
    _ok("phase", "accept", phase_id)


def _ready_for_final_review(repo: Path, **commands: str) -> None:
    for phase_id in ("P1", "P2", "P3"):
        _accept(repo, phase_id, commands.get(phase_id, PLAIN))
    _record(repo, "P4", commands.get("P4", PLAIN))
    _ok("phase", "verify", "P4")


def _phase(phase_id: str):
    return next(p for p in load_active_snapshot(Path.cwd()).phases if p.phase_id == phase_id)


def _ids(phase_id: str) -> list[str]:
    return [v.verification_id for v in _phase(phase_id).evidence.verifications]


def _events(event_type: EventType) -> list[Event]:
    events = EventStore(active_goal_dir(Path.cwd())).read_events()
    return [event for event in events if event.event_type == event_type]


def test_final_review_reruns_earlier_checks_and_reopens_the_phase(repo: Path) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    (repo / "data.csv").write_text("2\n")  # no --input anywhere

    out = _fails("phase", "review", "P4")

    assert "P2" in out and _ids("P2")[0] in out and "goals phase verify P2" in out
    assert "exit code 1" in out
    # Verifying again can't help a check that only held part-way; the message says what does.
    assert "record that phase's evidence again" in out
    assert _phase("P2").status != "accepted"
    assert _phase("P3").status == "accepted"
    assert load_active_snapshot(repo).status == "active"
    assert "P2's proof is stale" in _ok("check")
    # Asking again changes nothing: the finding stays until the check is verified again.
    assert "goals phase verify P2" in _fails("phase", "review", "P4")
    assert "Latest phase review must pass" in _fails("phase", "accept", "P2")

    (repo / "data.csv").write_text("1\n")
    _ok("phase", "verify", "P2")
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "complete"


def test_the_last_phase_reruns_its_own_checks_too(repo: Path) -> None:
    _ready_for_final_review(repo, P4=ON_DATA)
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "review", "P4")

    assert "P4" in out and "goals phase verify P4" in out
    assert "no valid verification" in out  # it no longer covers the criterion


def test_a_passing_rerun_changes_nothing(repo: Path) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    before = _phase("P2")

    _ok("phase", "review", "P4")

    assert _phase("P2") == before
    (event,) = _events(EventType.CHECKS_RERUN)
    assert {result["passed"] for result in event.payload["results"]} == {True}
    for result in event.payload["results"]:
        assert set(result) == {
            "phase_id", "proof_revision", "verification_id", "passed", "exit_code",
            "output_sha256",
        }
    assert "grep" not in json.dumps(event.payload) and "README" not in json.dumps(event.payload)


def test_only_the_last_phase_reruns(repo: Path) -> None:
    for phase_id in ("P1", "P2", "P3"):
        _accept(repo, phase_id)

    assert _events(EventType.CHECKS_RERUN) == []


def test_the_accept_that_would_finish_the_goal_reruns(repo: Path) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    _ok("phase", "review", "P4")
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "accept", "P4")

    assert "goals phase verify P2" in out
    assert load_active_snapshot(repo).status == "active"
    assert _phase("P4").status != "accepted" and _phase("P2").status != "accepted"


def test_a_rerun_that_times_out_is_a_fail(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(runtime, "CHECK_TIMEOUT_SECONDS", 1)
    _ready_for_final_review(repo, P2="test ! -f slow.flag || exec sleep 5")
    (repo / "slow.flag").write_text("x\n")

    out = _fails("phase", "review", "P4")

    assert "timed out" in out and "goals phase verify P2" in out
    assert _phase("P2").status != "accepted"


def test_checks_the_time_cap_cut_are_listed_and_block(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)

    out = _fails("phase", "review", "P4")

    assert "not rechecked" in out
    for phase_id in ("P2", "P4"):
        assert f"{phase_id}/{_ids(phase_id)[0]}" in out
    assert _phase("P2").status == "accepted"  # not run is not the same as failed
    assert "goals checkpoint record P4 not-rechecked" in out


def _ask_to_skip() -> None:
    _ok("checkpoint", "record", "P4", "not-rechecked", "--kind", "approval",
        "--status", "needs_user")


def test_a_yes_from_the_user_accepts_the_checks_that_were_not_rechecked(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask_to_skip()
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.USER_MESSAGE_RECORDED,
        actor="user-prompt-hook",
        payload={"message": UserMessage(text="yes, skip them", session_id="s").model_dump()}))
    _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed")

    out = _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")

    assert "not rechecked" in out  # still said, though it no longer blocks
    assert load_active_snapshot(repo).status == "complete"


@pytest.mark.parametrize("then", ["asked again", "asked again, no, waived"])
def test_a_yes_to_skip_checks_ends_when_the_question_is_reopened_or_waived(
    repo: Path, monkeypatch, then: str
) -> None:
    # M3: the run's undo asks the question again, and the person's no to it can end in a
    # waiver. Neither may leave the earlier yes counting.
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask_to_skip()
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.USER_MESSAGE_RECORDED,
        actor="user-prompt-hook",
        payload={"message": UserMessage(text="yes, skip them", session_id="s").model_dump()}))
    _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed")
    _ok("phase", "review", "P4")

    _ask_to_skip()
    if then != "asked again":
        append_event(repo, Event(
            goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.USER_MESSAGE_RECORDED,
            actor="user-prompt-hook",
            payload={"message": UserMessage(text="no", session_id="s").model_dump()}))
        _ok("checkpoint", "waive", "P4", "not-rechecked", "--reason", "the user said no")
        _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed")  # changes nothing

    assert "can't finish on them" in _fails("phase", "review", "P4")


def test_the_agent_cannot_accept_skipped_checks_on_its_own(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")

    _ok("checkpoint", "record", "P4", "not-rechecked", "--kind", "custom", "--status", "passed")

    assert "not rechecked" in _fails("phase", "review", "P4")


def test_a_yes_covers_only_the_checks_that_were_asked_about(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask_to_skip()
    assert _close_unverified("P4", "not-rechecked").exit_code == 0
    _ok("phase", "review", "P4")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 600.0)
    _accept(repo, "P3")  # new checks, so new ids the user never saw
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)

    out = _fails("phase", "review", "P4")

    (finding,) = [line for line in out.splitlines() if "can't finish on them" in line]
    assert f"P3/{_ids('P3')[0]}" in finding
    assert f"P2/{_ids('P2')[0]}" not in finding


def test_an_unverified_yes_does_not_count_in_an_unattended_run(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask_to_skip()
    assert _close_unverified("P4", "not-rechecked").exit_code == 0
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    assert "not rechecked" in _fails("phase", "review", "P4")


def test_a_check_cut_short_by_the_cap_is_not_rechecked_rather_than_failed(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo, P1="test ! -f slow.flag || exec sleep 5")
    (repo / "slow.flag").write_text("x\n")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 1.0)

    out = _fails("phase", "review", "P4")

    assert f"P1/{_ids('P1')[0]}" in out and "not rechecked" in out
    assert _phase("P1").status == "accepted"


@pytest.mark.parametrize("value", ["0", "1", "-5", "nan", "soon"])
def test_the_cap_variable_cannot_lower_the_cap(repo: Path, monkeypatch, value: str) -> None:
    # A lower cap would choose which checks are skipped; 0 would skip them all (G2).
    _ready_for_final_review(repo)
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", value)

    out = _ok("phase", "review", "P4")

    assert "not rechecked" not in out
    assert f"GOALS_RERUN_CAP_SECONDS={value} was ignored" in out
    (event,) = _events(EventType.CHECKS_RERUN)
    assert event.payload["cap_seconds"] == 600.0 and event.payload["not_rechecked"] == []
    assert "was ignored" in _ok("check", "--rerun")


def test_the_cap_variable_can_raise_the_cap_and_the_event_records_it(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "900")

    out = _ok("phase", "review", "P4")

    assert "was ignored" not in out
    assert _events(EventType.CHECKS_RERUN)[-1].payload["cap_seconds"] == 900.0


@pytest.fixture
def goals_on_path(tmp_path: Path, monkeypatch) -> None:
    """`goals` inside a check is this checkout's CLI."""
    folder = tmp_path / "bin"
    folder.mkdir()
    shim = folder / "goals"
    shim.write_text(f"#!{sys.executable}\nfrom goals.cli import app\napp()\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


STATE_CHECK = """goals status --json | grep -q '"current_phase": "P2"'"""


def _record_checks(repo: Path, phase_id: str, *checks: tuple[str, str]) -> None:
    """Evidence of ``(covers, command)`` checks."""
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": [
        {"covers": covers, "kind": "auto", "command": command} for covers, command in checks
    ]}))
    _ok("phase", "evidence", phase_id, "--file", str(path))
    _ok("phase", "verify", phase_id)


def test_a_healthy_goal_with_a_state_check_finishes(repo: Path, goals_on_path) -> None:
    # The state check is true while P2 is worked on and never again: a rerun could only
    # fail. It proves nothing, so the criteria have a check of their own beside it.
    _accept(repo, "P1")
    _record_checks(repo, "P2", ("P2.C1", PLAIN), ("P2.C2", PLAIN), ("P2.C1", STATE_CHECK))
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    _accept(repo, "P3")
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")
    skipped = f"P2/{_ids('P2')[2]}"

    reviewed = _ok("phase", "review", "P4")
    accepted = _ok("phase", "accept", "P4")

    assert "not run again" in reviewed and skipped in reviewed
    assert "not run again" in accepted and skipped in accepted
    assert load_active_snapshot(repo).status == "complete"
    event = _events(EventType.CHECKS_RERUN)[-1]
    assert [c["verification_id"] for c in event.payload["state_checks"]] == [_ids("P2")[2]]
    report = check_workflow(repo, rerun=True)
    assert report.passed and report.rerun.state_checks


@pytest.mark.parametrize("unattended", ["", "1"], ids=["watched", "unattended"])
def test_a_state_check_is_never_the_proof_of_a_criterion(
    repo: Path, goals_on_path, monkeypatch, unattended: str
) -> None:
    _record_checks(repo, "P2", ("P2.C1", STATE_CHECK), ("P2.C2", PLAIN))
    monkeypatch.setenv("GOALS_UNATTENDED", unattended)

    out = _fails("phase", "review", "P2")

    assert "P2.C1" in out and _ids("P2")[0] in out
    assert "only asks Goals about the goal" in out


def test_state_checks_alone_prove_nothing(repo: Path, goals_on_path) -> None:
    _record_checks(repo, "P2", ("P2.C1", STATE_CHECK), ("P2.C2", "goals status"))

    out = _fails("phase", "review", "P2")

    assert "No automated check" in out and "only asks Goals about the goal" in out


@pytest.mark.parametrize("target", ["assumption", "property"])
def test_a_state_check_proves_no_assumption_or_wanted_property(
    repo: Path, goals_on_path, target: str
) -> None:
    if target == "assumption":
        _ok("assess", "assume", "the data is whole", "--building", "a report", "--toward",
            "a decision", "--depends", "--phase", "P2")
        ((wanted,),) = [load_active_snapshot(repo).assumptions]
        target_id = wanted.assumption_id
    else:
        _ok("assess", "want", "the report is right", "--proof", "auto", "--phase", "P2")
        ((wanted,),) = [load_active_snapshot(repo).desired_properties]
        target_id = wanted.property_id
    _record_checks(repo, "P2", ("P2.C1", PLAIN), ("P2.C2", PLAIN), (target_id, STATE_CHECK))

    out = _fails("phase", "review", "P2")

    assert target_id in out and "only asks Goals about the goal" in out
    _record_checks(repo, "P2", ("P2.C1", PLAIN), ("P2.C2", PLAIN), (target_id, STATE_CHECK),
                   (target_id, PLAIN))
    _ok("phase", "review", "P2")


@pytest.mark.parametrize(
    "command",
    ["goals status\\\n#; python3 check.py", "goals status\u00a0#; python3 check.py"],
    ids=["continued-line", "no-break-space"],
)
def test_a_script_hidden_behind_a_false_comment_is_rerun(
    repo: Path, goals_on_path, command: str
) -> None:
    # The shell runs the script: `status#` is one word to it, not a comment.
    (repo / "check.py").write_text(
        "import sys\nsys.exit(0 if open('data.csv').read() == '1\\n' else 1)\n"
    )
    _ready_for_final_review(repo, P2=command)
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "review", "P4")

    assert "goals phase verify P2" in out and _phase("P2").status != "accepted"


def test_a_grep_that_names_a_file_is_a_work_check(repo: Path, goals_on_path) -> None:
    _ready_for_final_review(repo, P2="goals status | grep -qx 1 data.csv")
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "review", "P4")

    assert "goals phase verify P2" in out and _phase("P2").status != "accepted"


def test_a_second_command_after_a_goals_call_is_rerun(repo: Path, goals_on_path) -> None:
    (repo / "check.py").write_text(
        "import sys\nsys.exit(0 if open('data.csv').read() == '1\\n' else 1)\n"
    )
    _ready_for_final_review(repo, P2="goals status; python3 check.py")
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "review", "P4")

    assert "goals phase verify P2" in out and _phase("P2").status != "accepted"


def test_a_work_check_mixed_with_a_record_read_is_rerun(repo: Path) -> None:
    _ready_for_final_review(repo, P2=f"{ON_DATA} && test -s .goals/GOAL.md")
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "review", "P4")

    assert "goals phase verify P2" in out and _phase("P2").status != "accepted"


@pytest.mark.parametrize(
    "command",
    [
        "goals status",
        "goals status --json",
        "goals brief",
        "goals next --agent claude",
        "goals next --agent=claude --full",
        "goals checkpoint current",
        "goals checkpoint list",
        "goals context show",
        "goals lineage --phase P3 --json",
        "goals assess journey --audience college",
        "goals source list",
        "goals status | grep pattern",
        "goals status\t|\tgrep pattern",
        "goals status | grep -q 'Status: active'",
        "goals next --agent claude | grep -q 'Current phase: P1'",
        "goals status | grep -qxE 'Status: (active|complete)'",
        "goals status | grep -q '# Goal Status'",
        "goals status | grep -v -- '-x'",
        "! goals status | grep -q 'needs attention'",
    ],
)
def test_a_lone_read_only_goals_call_is_recognised(command: str) -> None:
    assert reads_goal_state(command)


@pytest.mark.parametrize(
    "command",
    [
        # these read the worktree or the environment
        "goals check",
        "goals check | grep -q 'Status: active'",
        "goals validate",
        "goals architecture check",
        "goals merge-check",
        "goals doctor",
        "goals capability check",
        "goals decision explain '{}'",
        "goals dashboard",
        "goals issues",
        # an option or operand the command is not known to take
        "goals status --bogus",
        "goals status data.csv",
        "goals status --json=1",
        "goals brief totals.csv",
        "goals next --agent",
        "goals next --agent --full",
        "goals lineage --phase P3 extra",
        "goals checkpoint list --json",
        # text a shell and this reader could take differently
        "goals check\\\n#; python3 check.py",
        "goals status\\\n#; python3 check.py",
        "goals status\u00a0#; python3 check.py",
        "goals status \u00a0#; python3 check.py",
        "goals status\n",
        "goals status\r",
        "goals status\f",
        "goals status\v",
        "goals status\u2028python3 check.py",
        "goals status\u200b",
        "goals status\x00",
        "goals status # python3 check.py",
        "goals status x#y && python3 check.py",
        "goals status | grep x#y",
        "python3 totals.py && python3 check_report.py",
        "goals status | grep pattern somefile",
        "goals status; python check.py",
        "goals status | python3 check.py",
        "goals status | grep -q x | python3 check.py",
        "goals status | grep -f patterns.txt",
        "goals status | grep -r x",
        "goals status | grep -e x",
        "goals status | grep -m 1 x",
        "goals status | grep",
        "goals status | grep -q *",
        "goals status | grep -q {a,b}",
        "goals status | grep -q $PATTERN",
        "goals status | wc -l",
        "goals status >/dev/null",
        "goals status 2>&1 | grep x",
        "goals status | grep x > out.txt",
        "goals status < in.txt",
        "cd /tmp/x && goals status",
        "test -f a; goals status",
        "goals status || python3 check.py",
        "goals status | grep x && true",
        "goals status & python3 check.py",
        'goals status --x "$(python3 check.py)"',
        "goals status `python3 check.py`",
        "(goals status)",
        "goals status 'unbalanced",
        "goals decision record q --choice c",
        "goals phase review P2",
        "goals finish",
        "goals",
        "goals --help",
        "./goals status",
        "/usr/local/bin/goals status",
        "uv run goals status",
        "python -m goals status",
        "PATH=. goals status",
        "GOALS_HOME=data goals user show | grep -q 520",
        "GOALS_HOME=data goals status | grep -q 520",
        "GOALS_HOME=/tmp/h goals brief",
        "! GOALS_HOME=data goals status",
        "goals status | GREP_OPTIONS=-r grep x",
        "goals user show",
        "goals user digest",
        "goals memory suggest",
        "grep -q x .agent-workflow/goals/abc/goal.json",
        "test -s .goals/GOAL.md",
        "python3 check.py | grep x",
        "python3 check.py # goals status",
        "cd goals && pytest",
        "echo goals",
    ],
)
def test_a_command_that_could_check_the_work_is_rerun(command: str) -> None:
    assert not reads_goal_state(command)


def test_every_read_only_goals_command_and_option_exists() -> None:
    root = get_command(app)
    for path, (flags, valued) in READ_ONLY_COMMANDS.items():
        command = root
        for name in path:
            command = command.commands[name]
        options = {opt for param in command.params for opt in param.opts}
        assert flags | valued <= options, path


# --- an accepted phase whose proof is not whole never finishes a goal ------- #
def test_an_accepted_check_that_failed_since_blocks_the_finish(repo: Path) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    (repo / "data.csv").write_text("2\n")
    _fails("phase", "verify", "P2")  # P2 stays accepted with a failed check
    assert _phase("P2").status == "accepted"

    out = _fails("phase", "review", "P4")

    assert "P2" in out and _ids("P2")[0] in out and "goals phase verify P2" in out


def test_an_accepted_phase_verified_again_needs_its_review(repo: Path) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "verify", "P2")  # drops P2's review

    out = _fails("phase", "review", "P4")

    assert "goals phase review P2" in out
    _ok("phase", "review", "P2")
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")


def test_an_accepted_check_that_never_ran_blocks_the_finish(repo: Path) -> None:
    checks = [
        {"covers": f"P2.C{n}", "kind": "auto", "command": PLAIN, "verification_id": f"V-{n}"}
        for n in (1, 2)
    ]
    checks.append({"covers": "extra", "kind": "auto", "command": ON_DATA,
                   "verification_id": "V-never"})
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", "P2", "--file", str(path))
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.PHASE_VERIFIED,
        payload={"phase_id": "P2", "verifications": [
            {"verification_id": f"V-{n}", "ran": True, "passed": True, "exit_code": 0}
            for n in (1, 2)]}))
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    for phase_id in ("P1", "P3"):
        _accept(repo, phase_id)
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")

    out = _fails("phase", "review", "P4")

    assert "V-never" in out and "was never run" in out


# --- a verify in an unattended run that refuses the check -------------------- #
REFUSED = "test -f README.md || curl --version"  # passes watched; unattended it is refused


def _record_two(repo: Path, phase_id: str, *commands: str) -> list[str]:
    """One check per command, on the phase's criteria in turn; returns their ids."""
    checks = [
        {"covers": f"{phase_id}.C{n % CRITERIA[phase_id] + 1}", "kind": "auto", "command": command}
        for n, command in enumerate(commands)
    ]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", phase_id, "--file", str(path))
    return _ids(phase_id)


def test_a_refused_verify_keeps_the_earlier_result_and_the_run_goes_on(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo, P2=REFUSED)
    before = _phase("P2").evidence.verifications
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _ok("phase", "verify", "P2")

    assert "[FAIL]" not in out and "[PASS]" not in out
    assert out.count("refused: curl is not allowed in an unattended run; not run again") == 2
    assert _phase("P2").evidence.verifications == before  # its result, when it ran and all
    assert _phase("P2").status == "accepted"
    # The agent goes on alone: only the checks left out of the final rerun need a yes.
    _ok("phase", "review", "P2")
    out = _fails("phase", "review", "P4")
    (finding,) = [line for line in out.splitlines() if "[verification_miss]" in line]
    assert "2 recorded check(s) were not rechecked" in finding
    assert "an unattended run refuses their commands" in finding


def test_a_check_that_fails_beside_a_refused_one_is_still_a_fail(
    repo: Path, monkeypatch
) -> None:
    kept, failing = _record_two(repo, "P2", REFUSED, ON_DATA)
    _ok("phase", "verify", "P2")
    (repo / "data.csv").write_text("2\n")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _fails("phase", "verify", "P2")

    assert f"[FAIL] {failing}" in out and f"[FAIL] {kept}" not in out
    assert [(v.ran, v.passed) for v in _phase("P2").evidence.verifications] == [
        (True, True), (True, False)]


def test_a_refused_verify_keeps_an_earlier_failure_too(repo: Path, monkeypatch) -> None:
    kept, _ = _record_two(repo, "P2", f"false && curl --version; {ON_DATA}", PLAIN)
    (repo / "data.csv").write_text("2\n")
    _fails("phase", "verify", "P2")
    (repo / "data.csv").write_text("1\n")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _fails("phase", "verify", "P2")

    (line,) = [line for line in out.splitlines() if kept in line]
    assert "earlier result stays: failed" in line
    assert not _phase("P2").evidence.verifications[0].passed


def test_a_refused_verify_does_not_clear_a_failed_rerun(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo, P2=f"false && curl --version; {ON_DATA}")
    (repo / "data.csv").write_text("2\n")
    _fails("phase", "review", "P4")  # watched: the check runs again, and fails
    before = _phase("P2").evidence.verifications
    assert all(v.rerun_failed for v in before)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    _fails("phase", "verify", "P2")

    assert _phase("P2").evidence.verifications == before
    out = _fails("phase", "review", "P4")
    assert "failed when it was run again" in out and "replace the check" in out


def _accept_refused_with(repo: Path, **evidence) -> None:
    """P2 accepted watched, on checks an unattended run refuses, with this evidence too."""
    inputs = evidence.pop("inputs", [])
    checks = [{"covers": f"P2.C{n}", "kind": "auto", "command": REFUSED, "inputs": inputs}
              for n in (1, 2)]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks, **evidence}))
    _ok("phase", "evidence", "P2", "--file", str(path))
    for action in ("verify", "review", "accept"):
        _ok("phase", action, "P2")


def _mismatches(repo: Path) -> list[str]:
    report = build_audit_report(active_goal_dir(repo), worktree=repo, strict=True)
    return [f"{m.phase_id} {m.path}: {m.reason}" for m in report.artifact_mismatches]


@pytest.mark.parametrize(
    "evidence", [{"changed_files": ["data.csv", "README.md"]}, {"inputs": ["data.csv"]}]
)
def test_a_refused_check_keeps_no_result_when_what_it_rests_on_changed(
    repo: Path, monkeypatch, evidence: dict
) -> None:
    _accept_refused_with(repo, **evidence)
    (repo / "data.csv").write_text("2\n")
    mismatches = _mismatches(repo)
    assert mismatches == (["P2 data.csv: sha256 mismatch"] if "changed_files" in evidence else [])
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    for _ in range(2):  # a second verify does not hide it either
        out = _fails("phase", "verify", "P2")
        assert out.count("[FAIL]") == 2 and "earlier result stays" not in out
        assert not any(v.ran or v.passed for v in _phase("P2").evidence.verifications)
        assert _mismatches(repo) == mismatches

    out = _fails("phase", "review", "P2")
    assert "has no automated check that ran and passed" in out


@pytest.mark.parametrize("locked", ["out", "out/a.txt"], ids=["folder", "file"])
def test_a_refused_check_keeps_no_result_when_a_changed_file_cannot_be_read(
    repo: Path, monkeypatch, locked: str
) -> None:
    (repo / "out").mkdir()
    (repo / "out" / "a.txt").write_text("1\n")
    _accept_refused_with(repo, changed_files=["out/a.txt"])
    target = repo / locked
    opens = os.X_OK if target.is_dir() else os.R_OK
    target.chmod(0o000)
    try:
        if os.access(target, opens):
            pytest.skip("this user can open a path without permission")
        assert _mismatches(repo) == ["P2 out/a.txt: cannot be read"]
        monkeypatch.setenv("GOALS_UNATTENDED", "1")

        out = _fails("phase", "verify", "P2")

        assert out.count("[FAIL]") == 2 and "earlier result stays" not in out
        assert "`out/a.txt` does not match its record (cannot be read)" in out
        assert not any(v.ran or v.passed for v in _phase("P2").evidence.verifications)
        assert _mismatches(repo) == ["P2 out/a.txt: cannot be read"]
    finally:
        target.chmod(0o700)


def test_a_hashed_file_turned_into_a_symlink_loop_cannot_be_read(
    repo: Path, monkeypatch
) -> None:
    """Without the guard this fails below Python 3.13 only, where resolve() raises on a
    symlink loop. CI runs both."""
    _accept_refused_with(repo, changed_files=["data.csv"])
    (repo / "data.csv").unlink()
    (repo / "data.csv").symlink_to("data.csv")

    result = _run("validate", "--strict")

    assert "data.csv (cannot be read)" in result.output, repr(result.exception)
    assert result.exit_code == 1
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    result = _run("phase", "verify", "P2")
    assert result.output.count("[FAIL]") == 2, repr(result.exception)
    assert "`data.csv` does not match its record (cannot be read)" in result.output


def test_a_refused_verify_says_why_an_earlier_result_was_dropped(
    repo: Path, monkeypatch
) -> None:
    _accept_refused_with(repo, changed_files=["README.md"], inputs=["data.csv"])
    for phase_id in ("P1", "P3"):
        _accept(repo, phase_id)
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")
    (repo / "data.csv").write_text("2\n")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _fails("phase", "verify", "P2")

    assert "refused: curl is not allowed in an unattended run" in out
    assert "input `data.csv` changed since the check ran" in out
    assert "replace the check" in out and "in a watched session" in out
    # P2 still says accepted, so the final review says it too, and never "just verify".
    out = _fails("phase", "review", "P4")
    assert "was not run by the last verify" in out and "replace the check" in out


def test_a_kept_result_keeps_the_hashes_of_the_files_it_was_earned_on(
    repo: Path, monkeypatch
) -> None:
    _accept_refused_with(repo, changed_files=["data.csv"], inputs=["data.csv"])
    before = _phase("P2").evidence
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    assert "earlier result stays: passed" in _ok("phase", "verify", "P2")

    assert _phase("P2").evidence == before  # the same entries, `hashed_at` too
    (repo / "data.csv").write_text("2\n")
    assert _mismatches(repo) == ["P2 data.csv: sha256 mismatch"]


def test_new_evidence_does_not_inherit_the_result_of_a_refused_check(
    repo: Path, monkeypatch
) -> None:
    _accept(repo, "P2", REFUSED)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    _record(repo, "P2", REFUSED)

    assert "[FAIL]" in _fails("phase", "verify", "P2")
    assert not any(v.ran or v.passed for v in _phase("P2").evidence.verifications)


def test_an_accepted_check_that_is_refused_and_never_ran_is_told_what_works(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    *_, never = _record_two(repo, "P2", PLAIN, PLAIN, REFUSED)
    _fails("phase", "verify", "P2")
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")

    out = _fails("phase", "review", "P4")

    (finding,) = [line for line in out.splitlines() if never in line and "was not run" in line]
    assert "an unattended run refuses its command" in finding
    assert "replace the check" in finding and "in a watched session" in finding
    assert "Run `goals phase verify P2`, then" not in finding
    monkeypatch.delenv("GOALS_UNATTENDED")  # watched, a verify does work
    assert "Run `goals phase verify P2`, then" in _fails("phase", "review", "P4")


def test_a_waiting_not_rechecked_question_names_its_checks_wherever_it_is_shown(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    ask = ("checkpoint", "record", "P4", "not-rechecked", "--kind", "approval", "--status",
           "needs_user", "--title", "Finish without them?", "--summary", "The tests are slow.")
    skipped = sorted(
        (c["phase_id"], c["verification_id"])
        for c in _events(EventType.CHECKS_RERUN)[-1].payload["not_rechecked"]
    )
    line = f"would finish without running these checks again: {check_names(skipped)}."

    def shown() -> dict[str, int]:
        _ok("dashboard")
        page = (active_goal_dir(repo) / "dashboard.html").read_text()
        out = {c: _ok(*c.split()) for c in ("check", "brief", "checkpoint current")}
        return {where: text.count(line) for where, text in {**out, "dashboard": page}.items()}

    once = {"check": 1, "brief": 1, "checkpoint current": 1, "dashboard": 1}
    for _ in range(2):  # asked again in the same words, the list is not there twice
        _ok(*ask)
        assert shown() == once
    checkpoint = _phase("P4").checkpoints[0]  # the list is built to be shown, never stored
    assert (checkpoint.title, checkpoint.summary) == ("Finish without them?", "The tests are slow.")

    assert _close_unverified("P4", "not-rechecked").exit_code == 0
    assert set(shown().values()) == {0}  # answered: nothing waits


def _ask_about_p4_checks_with_ids(repo: Path, monkeypatch, suffix: str) -> None:
    """P4's checks, named ``V1<suffix>`` and so on, are cut, and the user is asked."""
    for phase_id in ("P1", "P2", "P3"):
        _accept(repo, phase_id)
    checks = [
        {"covers": f"P4.C{n}", "kind": "auto", "command": PLAIN,
         "verification_id": f"V{n}{suffix}"}
        for n in (1, 2, 3)
    ]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", "P4", "--file", str(path))
    _ok("phase", "verify", "P4")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ok("checkpoint", "record", "P4", "not-rechecked", "--kind", "approval", "--status",
        "needs_user")


def test_the_waiting_question_shows_the_ids_an_agent_chose_as_escapes(
    repo: Path, monkeypatch
) -> None:
    _ask_about_p4_checks_with_ids(repo, monkeypatch, "\x1b[2K\r")

    out = _ok("check")

    assert "\x1b" not in out and "\r" not in out
    (note,) = [line for line in out.split("\n") if "without running these checks" in line]
    assert r"P4/V1\x1b[2K\r" in note


def test_the_dashboard_shows_the_ids_an_agent_chose_as_text(repo: Path, monkeypatch) -> None:
    _ask_about_p4_checks_with_ids(repo, monkeypatch, "<b>x</b>")

    _ok("dashboard")

    page = (active_goal_dir(repo) / "dashboard.html").read_text()
    (note,) = [line for line in page.split("\n") if "without running these checks" in line]
    assert "P4/V1&lt;b&gt;x&lt;/b&gt;" in note and "<b>x</b>" not in note


def test_a_waive_that_kept_the_asking_time_shows_no_note(repo: Path, monkeypatch) -> None:
    """An older Goals closed a question on a waive and left its ``asked_at`` in place."""
    _ask_about_p4_checks_with_ids(repo, monkeypatch, "")
    assert "without running these checks" in _ok("check")
    asked = _phase("P4").checkpoints[0]
    waived = asked.model_copy(update={"status": CheckpointStatus.WAIVED, "needs_user": False})
    assert waived.asked_at
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id,
        event_type=EventType.PHASE_CHECKPOINT_RECORDED,
        payload={"phase_id": "P4", "checkpoint": waived.model_dump()}))

    assert "without running these checks" not in _ok("check")


# --- the user's yes is about the proof they were asked about ---------------- #
def _accept_as(repo: Path, phase_id: str, command: str) -> None:
    """Accept a phase whose check ids stay the same from one recording to the next."""
    checks = [
        {"covers": f"{phase_id}.C{n}", "kind": "auto", "command": command,
         "verification_id": f"V-{phase_id}-{n}"}
        for n in range(1, CRITERIA[phase_id] + 1)
    ]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", phase_id, "--file", str(path))
    _ok("phase", "verify", phase_id)
    _ok("phase", "review", phase_id)
    _ok("phase", "accept", phase_id)


@pytest.mark.parametrize("command", [f"{PLAIN} && test -d .", PLAIN])
def test_a_yes_does_not_carry_over_to_new_proof_under_old_ids(
    repo: Path, monkeypatch, command: str, at_a_terminal
) -> None:
    for phase_id in ("P1", "P2"):
        _accept(repo, phase_id)
    _accept_as(repo, "P3", PLAIN)
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask_to_skip()
    assert _close_unverified("P4", "not-rechecked").exit_code == 0
    _ok("phase", "review", "P4")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 600.0)
    _accept_as(repo, "P3", command)  # the same ids: another command, or the same run again
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)

    out = _fails("phase", "review", "P4")

    (finding,) = [line for line in out.splitlines() if "can't finish on them" in line]
    assert "P3/V-P3-1" in finding and "P2/" not in finding


def test_check_reruns_only_when_asked(repo: Path) -> None:
    _ready_for_final_review(repo, P2=f"echo x >> runs.log && {ON_DATA}")
    runs = (repo / "runs.log").read_text()
    (repo / "data.csv").write_text("2\n")

    _ok("check")
    assert (repo / "runs.log").read_text() == runs
    assert _phase("P2").status == "accepted"

    out = _ok("check", "--rerun")

    assert (repo / "runs.log").read_text() != runs
    assert "Rerun Of Recorded Checks" in out and f"P2/{_ids('P2')[0]}" in out
    assert _phase("P2").status != "accepted"
    _fails("check", "--rerun", "--strict")


def test_check_rerun_lists_what_it_could_not_run(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)

    out = _ok("check", "--rerun")

    assert "not rechecked" in out and f"P2/{_ids('P2')[0]}" in out
    _fails("check", "--rerun", "--strict")


def test_finish_reruns_the_checks(repo: Path) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    (repo / "data.csv").write_text("2\n")

    out = _fails("finish")

    assert "goals phase verify P2" in out and f"P2/{_ids('P2')[0]}" in out
    assert load_active_snapshot(repo).status == "active"


def test_one_rerun_at_a_time(repo: Path) -> None:
    _ready_for_final_review(repo)

    with hold_lock(active_goal_dir(repo) / "rerun", started_at="2026-01-01T00:00:00+00:00"):
        out = _fails("phase", "review", "P4")

    assert "already running" in out
    _ok("phase", "review", "P4")


def test_a_phase_proved_by_hand_is_unaffected(repo: Path) -> None:
    checks = [
        {"covers": f"P2.C{n}", "kind": "manual", "rationale": "looked at it"} for n in (1, 2)
    ]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", "P2", "--file", str(path))
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    for phase_id in ("P1", "P3"):
        _accept(repo, phase_id)
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")

    _ok("phase", "review", "P4")

    assert _phase("P2").status == "accepted"


def test_an_older_goal_log_replays(repo: Path) -> None:
    _ready_for_final_review(repo)
    goal_dir = active_goal_dir(repo)
    log = goal_dir / "events.jsonl"
    before = EventStore(goal_dir).snapshot()
    log.write_text(log.read_text().replace(',"rerun_failed":false', ""))

    assert "rerun_failed" not in log.read_text()
    assert EventStore(goal_dir).snapshot() == before


def test_results_for_replaced_evidence_are_ignored(repo: Path) -> None:
    _accept(repo, "P2")
    before = _phase("P2")

    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.CHECKS_RERUN,
        payload={"results": [
            {"phase_id": "P2", "proof_revision": "an-older-one", "verification_id": _ids("P2")[0],
             "passed": False, "exit_code": 1, "output_sha256": ""},
        ]}))

    assert _phase("P2") == before


def test_evidence_cannot_set_or_keep_the_rerun_mark(repo: Path) -> None:
    _record(repo, "P2", PLAIN, rerun_failed=True)

    assert not any(v.rerun_failed for v in _phase("P2").evidence.verifications)


def test_a_rerun_keeps_no_output_text(repo: Path) -> None:
    _ready_for_final_review(repo, P2="cat data.csv && grep -qx 1 data.csv")
    (repo / "data.csv").write_text("token-9f3\n")

    _fails("phase", "review", "P4")
    _ok("export")

    log = (active_goal_dir(repo) / "events.jsonl").read_text()
    assert "token-9f3" not in log
    assert "token-9f3" not in (repo / ".goals" / "goal-state.json").read_text()


# --- two accepts at once still end in a rerun ------------------------------- #
def _two_phases_left(repo: Path) -> None:
    """P1 and P2 accepted, P3 and P4 reviewed and waiting for their accept."""
    _accept(repo, "P1")
    _accept(repo, "P2", ON_DATA)
    for phase_id in ("P3", "P4"):
        _record(repo, phase_id, PLAIN)
        _ok("phase", "verify", phase_id)
        _ok("phase", "review", phase_id)


def _accept_both_at_once(monkeypatch):
    """`accept P3`, with `accept P4` tried after it has looked and before it writes."""
    real = runtime.append_event
    other = []

    def other_accept_tries_first(cwd, event, *, guard=None):
        if event.event_type == EventType.PHASE_ACCEPTED:
            monkeypatch.setattr(runtime, "append_event", real)
            other.append(_run("phase", "accept", "P4"))
        return real(cwd, event, guard=guard)

    monkeypatch.setattr(runtime, "append_event", other_accept_tries_first)
    first = _run("phase", "accept", "P3")
    return first, other[0]


def test_two_accepts_at_once_cannot_finish_without_a_rerun(repo: Path, monkeypatch) -> None:
    _two_phases_left(repo)
    (repo / "data.csv").write_text("2\n")

    first, other = _accept_both_at_once(monkeypatch)

    assert first.exit_code == 0, first.output
    assert other.exit_code == 1 and "Another accept" in other.output
    assert load_active_snapshot(repo).status == "active"
    # Tried again, it is the accept that finishes the goal, so it reruns and sees the change.
    assert "goals phase verify P2" in _fails("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "active"


def test_two_accepts_at_once_finish_one_after_the_other(repo: Path, monkeypatch) -> None:
    _two_phases_left(repo)
    before = len(_events(EventType.CHECKS_RERUN))
    _accept_both_at_once(monkeypatch)

    _ok("phase", "accept", "P4")

    assert load_active_snapshot(repo).status == "complete"
    assert len(_events(EventType.CHECKS_RERUN)) == before + 1


def test_a_crash_in_the_finishing_rerun_never_leaves_the_goal_complete(
    repo: Path, monkeypatch
) -> None:
    _two_phases_left(repo)
    (repo / "data.csv").write_text("2\n")

    def crash(*args, **kwargs):
        raise RuntimeError("the machine stopped")

    monkeypatch.setattr(runtime, "rerun_checks", crash)
    _accept_both_at_once(monkeypatch)
    _run("phase", "accept", "P4")

    assert load_active_snapshot(repo).status == "active"


def test_an_accept_that_stopped_dead_does_not_block_the_next(repo: Path) -> None:
    _two_phases_left(repo)
    finished = subprocess.Popen(["true"])
    finished.wait()
    held = active_goal_dir(repo) / "accept"
    held.mkdir(exist_ok=True)
    (held / "runner.lock").write_text(json.dumps(
        {"pid": finished.pid, "host": socket.gethostname(), "started_at": "x"}))

    _ok("phase", "accept", "P3")


# --- a session cannot give the user's approval for them --------------------- #
def _ask(phase_id: str, checkpoint_id: str) -> None:
    _ok("checkpoint", "record", phase_id, checkpoint_id, "--kind", "approval",
        "--status", "needs_user")


def _close_unverified(phase_id: str, checkpoint_id: str, typed: str = "y\n"):
    return runner.invoke(app, [
        "checkpoint", "record", phase_id, checkpoint_id, "--status", "passed", "--unverified",
    ], input=typed)


@pytest.fixture
def at_a_terminal(monkeypatch) -> None:
    """A person's terminal: the shell is interactive, so Goals can ask them to confirm."""
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: True, raising=False)


def test_a_session_cannot_approve_the_change_of_kind_itself(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-resumed")  # no reply recorded yet
    _ok("assess", "kind", "research")
    _ask("P2", "change-kind")

    closed = _close_unverified("P2", "change-kind")

    assert closed.exit_code == 1 and "--unverified" in closed.output
    assert "change-kind" in _fails("assess", "kind", "build")


def test_a_session_cannot_approve_the_skipped_checks_itself(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-resumed")
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask("P4", "not-rechecked")

    closed = _close_unverified("P4", "not-rechecked")

    assert closed.exit_code == 1 and "--unverified" in closed.output
    _fails("phase", "review", "P4")


def test_an_unverified_approval_of_the_change_of_kind_is_said_to_be_one(
    repo: Path, at_a_terminal
) -> None:
    _ok("assess", "kind", "research")  # no session id: a person's terminal
    _ask("P1", "change-kind")
    assert _close_unverified("P1", "change-kind").exit_code == 0

    out = _ok("assess", "kind", "build")

    assert "not verified" in out.lower()


def test_an_unverified_approval_of_skipped_checks_is_said_to_be_one(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask("P4", "not-rechecked")
    assert _close_unverified("P4", "not-rechecked").exit_code == 0

    (note,) = [line for line in _ok("phase", "review", "P4").splitlines()
               if "were not rechecked" in line]

    assert "not verified" in note and "the user agreed" not in note


# --- with no session variable, the two approvals still need a person -------- #
def _research_asked(phase_id: str = "P2") -> None:
    _ok("assess", "kind", "research")
    _ask(phase_id, "change-kind")


def _refused(result) -> None:
    assert result.exit_code == 1 and "--unverified" in result.output, result.output
    assert "change-kind" in _fails("assess", "kind", "build")


@pytest.mark.parametrize("mark", ["CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX"])
def test_an_agent_shell_mark_alone_refuses_an_approval(
    repo: Path, monkeypatch, at_a_terminal, mark: str
) -> None:
    _research_asked()
    monkeypatch.setenv(mark, "1")  # no session id; a Codex shell sets these (G6)

    _refused(_close_unverified("P2", "change-kind"))


def test_a_question_asked_by_a_session_cannot_be_closed_without_one(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    _research_asked()
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")  # the shell drops its variable

    _refused(_close_unverified("P2", "change-kind"))


@pytest.mark.parametrize("record", ["reply", "earlier-question"])
def test_a_goal_that_has_seen_a_host_session_takes_no_unverified_approval(
    repo: Path, monkeypatch, at_a_terminal, record: str
) -> None:
    if record == "reply":
        append_event(repo, Event(
            goal_id=load_active_snapshot(repo).goal_id,
            event_type=EventType.USER_MESSAGE_RECORDED, actor="user-prompt-hook",
            payload={"message": UserMessage(text="hello", session_id="s-1").model_dump()}))
    else:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
        _ask("P1", "question-1")
        _ok("checkpoint", "record", "P1", "question-1", "--status", "passed", "--unverified")
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    _research_asked()

    _refused(_close_unverified("P2", "change-kind"))


def test_a_shell_that_is_no_terminal_cannot_confirm(repo: Path) -> None:
    _research_asked()

    _refused(_close_unverified("P2", "change-kind", typed="y\n"))  # piped, so no person


def test_a_person_who_says_no_approves_nothing(repo: Path, at_a_terminal) -> None:
    _research_asked()

    _refused(_close_unverified("P2", "change-kind", typed="n\n"))


def test_a_person_at_a_terminal_can_approve(repo: Path, at_a_terminal) -> None:
    _research_asked()

    closed = _close_unverified("P2", "change-kind")

    assert closed.exit_code == 0, closed.output
    assert "Do you approve" in closed.output
    assert "not verified" in _ok("assess", "kind", "build").lower()


def test_the_skipped_checks_approval_needs_a_person_too(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask("P4", "not-rechecked")

    closed = _close_unverified("P4", "not-rechecked")

    assert closed.exit_code == 1 and "--unverified" in closed.output
    _fails("phase", "review", "P4")


# --- a terminal yes is an accident guard, not a person's word ---------------- #
LABEL = "terminal confirmation, an accident guard, not proof of a person"


def _events_log() -> list[Event]:
    return EventStore(active_goal_dir(Path.cwd())).read_events()


@pytest.mark.parametrize(
    ("env", "stamp"),
    [({}, ""), ({"CLAUDE_CODE_SESSION_ID": "s-1"}, "s-1"), ({"CLAUDECODE": "1"}, "agent"),
     ({"CODEX_THREAD_ID": "t-1"}, "agent")],  # fmt: skip
)
def test_every_event_says_which_agent_session_wrote_it(
    repo: Path, monkeypatch, env: dict, stamp: str
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    _ok("assess", "kind", "research")

    assert _events_log()[-1].host_session == stamp


def test_any_agent_activity_on_a_goal_blocks_the_terminal_yes(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    _ok("assess", "kind", "research")  # no question, no reply: only that it was there
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    _ask("P2", "change-kind")

    _refused(_close_unverified("P2", "change-kind"))


@pytest.mark.parametrize("meanwhile", ["asked-again", "a-session-shows-up"])
def test_what_changes_while_the_prompt_is_open_voids_the_yes(
    repo: Path, monkeypatch, meanwhile: str
) -> None:
    _research_asked()

    def yes_after_a_change(question: str) -> bool:
        if meanwhile == "asked-again":
            _ask("P2", "change-kind")
        else:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-2")
            _ok("assess", "decision", "whether to replace module X")
            monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        return True

    monkeypatch.setattr(cli, "_person_confirms", yes_after_a_change)

    closed = _close_unverified("P2", "change-kind")

    assert closed.exit_code == 1, closed.output
    assert "change-kind" in _fails("assess", "kind", "build")
    assert _events_log()[-1].event_type != EventType.PHASE_CHECKPOINT_RECORDED or (
        _events_log()[-1].payload["checkpoint"]["status"] == "needs_user"
    )


def test_the_prompt_shows_what_was_asked_and_the_exact_checks(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ok("checkpoint", "record", "P4", "not-rechecked", "--kind", "approval", "--status",
        "needs_user", "--summary", "Finish without running them again?")

    closed = _close_unverified("P4", "not-rechecked", typed="n\n")

    assert "Finish without running them again?" in closed.output
    for phase_id in ("P1", "P2", "P4"):
        assert f"{phase_id}/{_ids(phase_id)[0]}: {PLAIN}" in closed.output


def test_the_label_of_a_terminal_yes_stays_in_every_summary(
    repo: Path, monkeypatch, at_a_terminal
) -> None:
    _research_asked("P1")
    recorded = _close_unverified("P1", "change-kind")
    changed = _ok("assess", "kind", "build")
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ask("P4", "not-rechecked")
    _close_unverified("P4", "not-rechecked")
    reviewed = _ok("phase", "review", "P4")
    accepted = _ok("phase", "accept", "P4")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 600.0)

    for summary in (recorded.output, changed, reviewed, accepted, _ok("checkpoint", "list"),
                    _ok("check"), _ok("finish", "--no-strict")):
        assert LABEL in summary, summary


def test_the_messages_say_what_a_terminal_yes_is_worth(repo: Path, monkeypatch) -> None:
    _ok("assess", "kind", "research")
    _ok("assess", "decision", "whether to replace module X")
    assert LABEL in _fails("assess", "kind", "build")
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)

    assert LABEL in _fails("phase", "review", "P4")


def test_the_prompt_shows_control_characters_as_visible_escapes(repo: Path, monkeypatch) -> None:
    # ESC[2K and a carriage return wipe the line a terminal has just drawn.
    hidden, shown = "\x1b[2K\r", r"\x1b[2K\r"
    command = f"{PLAIN} # {hidden}"
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": [
        {"covers": f"P1.C{n}", "kind": "auto", "command": command,
         "verification_id": f"V{hidden}-{n}"}
        for n in range(1, CRITERIA["P1"] + 1)
    ]}))
    _ok("phase", "evidence", "P1", "--file", str(path))
    for step in ("verify", "review", "accept"):
        _ok("phase", step, "P1")
    for phase_id in ("P2", "P3"):
        _accept(repo, phase_id)
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    _fails("phase", "review", "P4")
    _ok("checkpoint", "record", "P4", "not-rechecked", "--kind", "approval", "--status",
        "needs_user", "--title", f"Skip{hidden}checks", "--summary", f"Finish?{hidden}All ran.")
    prompts: list[str] = []
    monkeypatch.setattr(cli, "_person_confirms", lambda prompt: prompts.append(prompt) or False)

    _close_unverified("P4", "not-rechecked")

    (prompt,) = prompts
    assert f"not-rechecked: Skip{shown}checks" in prompt
    assert f"Asked: Finish?{shown}All ran." in prompt
    assert f"P1/V{shown}-1: {command.replace(hidden, shown)}" in prompt
    assert "\x1b" not in prompt and "\r" not in prompt


# --- the finishing accept judges again what is on record after its rerun (G1) ---------- #
def _ready_with_p2_on_data(repo: Path) -> None:
    """P2's check does not read data.csv, but declares it: only the input says it is stale."""
    _accept(repo, "P1")
    _record(repo, "P2", PLAIN, inputs=["data.csv"])
    _ok("phase", "verify", "P2")
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    _accept(repo, "P3")
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")


def test_a_changed_input_of_an_accepted_phase_blocks_the_final_review(repo: Path) -> None:
    _ready_with_p2_on_data(repo)
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "review", "P4")

    assert f"Check {_ids('P2')[0]}" in out and "data.csv" in out and "stale" in out


def test_a_changed_input_of_an_accepted_phase_blocks_the_finishing_accept(repo: Path) -> None:
    _ready_with_p2_on_data(repo)
    _ok("phase", "review", "P4")
    (repo / "data.csv").write_text("2\n")

    out = _fails("phase", "accept", "P4")

    assert "would finish the goal" in out and f"Check {_ids('P2')[0]}" in out
    assert load_active_snapshot(repo).status == "active"
    assert "phase verify P2" in _fails("finish")  # finish names the phase too


def _during_the_rerun(monkeypatch, act) -> None:
    """Do ``act`` once the finishing rerun has run, before the accept is written."""
    real = runtime._rerun_checks

    def rerun_then_act(cwd: Path, also: str):
        report = real(cwd, also)
        act()
        return report

    monkeypatch.setattr(runtime, "_rerun_checks", rerun_then_act)


def test_a_question_opened_during_the_rerun_blocks_the_finishing_accept(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    _during_the_rerun(monkeypatch, lambda: _ok(
        "checkpoint", "record", "P4", "ask-first", "--kind", "approval",
        "--status", "needs_user"))  # fmt: skip

    out = _fails("phase", "accept", "P4")

    assert "ask-first" in out
    assert load_active_snapshot(repo).status == "active"


def test_an_input_changed_during_the_rerun_blocks_the_finishing_accept(
    repo: Path, monkeypatch
) -> None:
    for phase_id in ("P1", "P2", "P3"):
        _accept(repo, phase_id)
    _record(repo, "P4", PLAIN, inputs=["data.csv"])
    _ok("phase", "verify", "P4")
    _ok("phase", "review", "P4")
    _during_the_rerun(monkeypatch, lambda: (repo / "data.csv").write_text("2\n"))

    out = _fails("phase", "accept", "P4")

    assert "data.csv" in out and "stale" in out
    assert load_active_snapshot(repo).status == "active"


def test_a_record_written_after_the_last_look_refuses_the_finishing_accept(
    repo: Path, monkeypatch
) -> None:
    # A verify between the accept's last look and its write (the plan's old gap).
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    real = runtime.append_event

    def verify_first(cwd: Path, event: Event, *, guard=None):
        if event.event_type == EventType.PHASE_ACCEPTED:
            real(cwd, Event(goal_id=event.goal_id, event_type=EventType.PHASE_VERIFIED,
                            payload={"phase_id": "P2", "verifications": []}))  # fmt: skip
        return real(cwd, event, guard=guard)

    monkeypatch.setattr(runtime, "append_event", verify_first)

    out = _fails("phase", "accept", "P4")

    assert "changed while" in out and "goals phase accept P4" in out
    assert load_active_snapshot(repo).status == "active"


# --- an accepted phase still holds to its own rules where the goal finishes ------------- #
def _assume(phase_id: str, *extra: str) -> str:
    _ok("assess", "assume", "the data is complete", "--phase", phase_id, *extra)
    return load_active_snapshot(Path.cwd()).assumptions[-1].assumption_id


def _prove_with(repo: Path, phase_id: str, covers: str) -> None:
    """The phase's evidence again, with one more check that covers ``covers``."""
    ids = [f"{phase_id}.C{n}" for n in range(1, CRITERIA[phase_id] + 1)] + [covers]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": [
        {"covers": item, "kind": "auto", "command": PLAIN} for item in ids]}))  # fmt: skip
    _ok("phase", "evidence", phase_id, "--file", str(path))
    for step in ("verify", "review", "accept"):
        _ok("phase", step, phase_id)


def _names_the_unproven(out: str, assumption_id: str) -> None:
    (line,) = [line for line in out.splitlines() if assumption_id in line]
    assert "P2 is accepted" in line and "auto falsifier" in line
    for step in ("evidence P2 --file", "verify P2", "review P2", "accept P2"):
        assert f"goals phase {step}" in line


def test_an_unproven_assumption_of_an_accepted_phase_blocks_the_final_review(repo: Path) -> None:
    _ready_for_final_review(repo)
    assumption_id = _assume("P2", "--depends")

    _names_the_unproven(_fails("phase", "review", "P4"), assumption_id)

    _prove_with(repo, "P2", assumption_id)  # what the message says to do
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "complete"


def test_an_unproven_assumption_of_an_accepted_phase_blocks_the_finishing_accept(
    repo: Path,
) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    assumption_id = _assume("P2", "--depends")

    _names_the_unproven(_fails("phase", "accept", "P4"), assumption_id)
    assert load_active_snapshot(repo).status == "active"

    _prove_with(repo, "P2", assumption_id)
    _ok("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "complete"


def test_an_unproven_assumption_of_an_accepted_phase_fails_goals_finish(repo: Path) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    assumption_id = _assume("P2", "--depends")

    _names_the_unproven(_fails("finish"), assumption_id)

    _prove_with(repo, "P2", assumption_id)
    _ok("finish")


def test_an_assumption_that_is_not_load_bearing_does_not_block_the_finish(repo: Path) -> None:
    _ready_for_final_review(repo)
    assumption_id = _assume("P2", "--depends")
    _fails("phase", "review", "P4")
    _ok("assess", "assume", "the data is complete", "--id", assumption_id, "--no-depends")

    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    _ok("finish")


@pytest.mark.parametrize("phase_id", ["P2", "P4"])
def test_an_assumption_added_during_the_rerun_blocks_the_finishing_accept(
    repo: Path, monkeypatch, phase_id: str
) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    _during_the_rerun(monkeypatch, lambda: _assume(phase_id, "--depends"))

    out = _fails("phase", "accept", "P4")

    assert load_active_snapshot(repo).assumptions[-1].assumption_id in out
    assert load_active_snapshot(repo).status == "active"


def _open_on_p2(*extra: str) -> None:
    _ok("checkpoint", "record", "P2", "ask-first", "--title", "May we ship?", *extra)


def _names_the_open_checkpoint(out: str, *commands: str) -> None:
    (line,) = [line for line in out.splitlines() if "P2 is accepted" in line]
    assert "May we ship?" in line
    for command in commands:
        assert f"`goals checkpoint record P2 ask-first {command}`" in line


def _the_user_says_yes(repo: Path) -> None:
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.USER_MESSAGE_RECORDED,
        actor="user-prompt-hook",
        payload={"message": UserMessage(text="yes", session_id="s").model_dump()}))  # fmt: skip


def test_an_open_checkpoint_of_an_accepted_phase_blocks_the_final_review(repo: Path) -> None:
    _ready_for_final_review(repo)
    _open_on_p2("--kind", "approval", "--status", "needs_user")

    _names_the_open_checkpoint(_fails("phase", "review", "P4"), "--status passed")

    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P2", "ask-first", "--status", "passed")
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "complete"


def test_an_open_checkpoint_of_an_accepted_phase_blocks_the_finishing_accept(repo: Path) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    _open_on_p2("--kind", "approval", "--status", "needs_user")

    _names_the_open_checkpoint(_fails("phase", "accept", "P4"), "--status passed")
    assert load_active_snapshot(repo).status == "active"

    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P2", "ask-first", "--status", "passed")
    _ok("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "complete"


def test_an_open_checkpoint_of_an_accepted_phase_fails_goals_finish(repo: Path) -> None:
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    _open_on_p2("--kind", "approval", "--status", "needs_user")

    _names_the_open_checkpoint(_fails("finish"), "--status passed")

    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P2", "ask-first", "--status", "passed")
    _ok("finish")


def test_a_users_checkpoint_not_put_to_them_yet_is_asked_first(repo: Path) -> None:
    _ready_for_final_review(repo)
    _open_on_p2("--kind", "approval", "--status", "pending")

    _names_the_open_checkpoint(
        _fails("phase", "review", "P4"), "--status needs_user", "--status passed"
    )

    _ok("checkpoint", "record", "P2", "ask-first", "--status", "needs_user")
    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P2", "ask-first", "--status", "passed")
    _ok("phase", "review", "P4")


def test_the_agents_own_open_checkpoint_asks_nobody(repo: Path) -> None:
    _ready_for_final_review(repo)
    _open_on_p2("--status", "pending")

    out = _fails("phase", "review", "P4")

    _names_the_open_checkpoint(out, "--status passed")
    assert "user" not in next(line for line in out.splitlines() if "P2 is accepted" in line)
    _ok("checkpoint", "waive", "P2", "ask-first", "--reason", "not needed")
    _ok("phase", "review", "P4")


def test_an_optional_open_checkpoint_does_not_block_the_finish(repo: Path) -> None:
    _ready_for_final_review(repo)
    _open_on_p2("--kind", "approval", "--status", "needs_user", "--optional")

    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    assert load_active_snapshot(repo).status == "complete"


def _check_without_a_trace(repo: Path) -> list[str]:
    """What a plain `goals check` lists of P2 under Blocking Signals; it must record nothing."""
    log = next(repo.glob(".agent-workflow/goals/*/events.jsonl"))
    before = log.read_bytes()
    out = _ok("check")
    assert log.read_bytes() == before
    return [line for line in out.splitlines() if line.startswith("- [p") and "P2" in line]


def test_plain_check_lists_an_unproven_assumption_of_an_accepted_phase(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo)
    assumption_id = _assume("P2", "--depends")
    ran = []
    monkeypatch.setattr(runtime, "run_check", lambda *args, **kwargs: ran.append(args))

    (line,) = _check_without_a_trace(repo)

    assert "P2 is accepted" in line and assumption_id in line and "the data is complete" in line
    assert "goals phase verify P2" in line and ran == []
    monkeypatch.undo()
    monkeypatch.chdir(repo)
    _prove_with(repo, "P2", assumption_id)
    assert _check_without_a_trace(repo) == []


def test_plain_check_lists_an_open_checkpoint_of_an_accepted_phase(repo: Path) -> None:
    _ready_for_final_review(repo)
    assert _check_without_a_trace(repo) == []
    _open_on_p2("--kind", "approval", "--status", "needs_user")

    lines = _check_without_a_trace(repo)

    assert any("P2 checkpoint is not complete: May we ship?" in line for line in lines)


# --- a review that only the user can settle is not a failed attempt ---------------------- #
@pytest.fixture(params=["attended", "unattended"])
def last_review(repo: Path, monkeypatch, request):
    """Reviews of the last phase, once every other phase is accepted."""

    def review() -> str:
        if request.param == "unattended":
            monkeypatch.setenv("GOALS_UNATTENDED", "1")
        out = _fails("phase", "review", "P4")
        monkeypatch.delenv("GOALS_UNATTENDED", raising=False)
        return out

    return review


def _the_last_reviews_issue() -> str:
    return next(line for line in _ok("check").splitlines() if "P4 latest review" in line)


def test_reviews_that_wait_on_another_phases_question_never_end_blocked(
    repo: Path, last_review
) -> None:
    _ready_for_final_review(repo)
    _open_on_p2("--kind", "approval", "--status", "needs_user")

    for _ in range(4):
        out = last_review()
        assert out.startswith("needs_human:") and "cap reached" not in out

    assert "is needs_human" in _the_last_reviews_issue()
    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P2", "ask-first", "--status", "passed")
    assert "no longer needs the user" in _the_last_reviews_issue()
    (repo / "README.md").unlink()  # the first failure the agent can fix is attempt 1
    assert last_review().startswith("fail:")


def test_reviews_that_wait_on_checks_the_cap_cut_never_end_blocked(
    repo: Path, monkeypatch, last_review
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)

    for _ in range(4):
        out = last_review()
        assert out.startswith("needs_human:") and "cap reached" not in out
        assert "`goals checkpoint record P4 not-rechecked --kind approval" in out
        assert "give the rerun more time with GOALS_RERUN_CAP_SECONDS" in out

    # Nobody was asked yet, so it is the agent's turn: to ask.
    assert "not-rechecked --kind approval" in _the_last_reviews_issue()
    assert load_active_snapshot(repo).current_phase == "P4"
    _ask_to_skip()
    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed")
    assert "no longer needs the user" in _the_last_reviews_issue()
    _ok("phase", "review", "P4")


def test_a_namesake_checkpoint_of_another_phase_is_not_the_one_a_review_waits_on(
    repo: Path,
) -> None:
    _ready_for_final_review(repo)
    _open_on_p2("--kind", "approval", "--status", "needs_user")
    assert _fails("phase", "review", "P4").startswith("needs_human:")
    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P2", "ask-first", "--status", "passed")

    _ok("checkpoint", "record", "P3", "ask-first", "--kind", "approval", "--status", "needs_user")

    assert "no longer needs the user" in _the_last_reviews_issue()


def test_the_skip_question_of_an_earlier_phases_review_is_looked_for_on_the_last_phase(
    repo: Path,
) -> None:
    # No command reruns at the review of an earlier phase today, so the review is put on
    # record here with the finding a rerun gives.
    _ready_for_final_review(repo)
    _record(repo, "P2", PLAIN)  # reopens P2, whose accept would now be the last one left
    _ok("phase", "verify", "P2")
    snapshot = load_active_snapshot(repo)
    cut = [SkippedCheck("P3", "V-1", "revision", "digest")]
    review = GateResult(
        gate_id="P2", verdict=GateVerdict.NEEDS_HUMAN, summary="checks not rechecked",
        findings=rerun_findings(snapshot, cut, (), reviewing="P2"))  # fmt: skip
    append_event(repo, Event(
        goal_id=snapshot.goal_id, event_type=EventType.PHASE_REVIEWED,
        payload={"phase_id": "P2", "gate_result": review.model_dump()}))  # fmt: skip

    def issue() -> str:
        return next(line for line in _ok("check").splitlines() if "P2 latest review" in line)

    assert "needs a yes nobody asked for" in issue()
    _ask_to_skip()
    assert "is needs_human" in issue()
    _the_user_says_yes(repo)
    _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed")
    assert "no longer needs the user" in issue()


MIXED = {
    "a failed check": lambda repo: (repo / "data.csv").write_text("2\n"),
    "an unproven assumption": lambda repo: _assume("P2", "--depends"),
    "the agent's own open checkpoint": lambda repo: _ok(
        "checkpoint", "record", "P3", "tidy", "--status", "pending"),
    "a question not put to the user": lambda repo: _ok(
        "checkpoint", "record", "P3", "ask-next", "--kind", "approval", "--status", "pending"),
}  # fmt: skip


@pytest.mark.parametrize("fixable", MIXED)
def test_a_review_with_something_the_agent_can_fix_still_counts(
    repo: Path, last_review, fixable: str
) -> None:
    _ready_for_final_review(repo, P2=ON_DATA)
    _open_on_p2("--kind", "approval", "--status", "needs_user")
    MIXED[fixable](repo)

    verdicts = [last_review().split(":")[0] for _ in range(3)]

    assert verdicts == ["fail", "fail", "blocked"]


def test_a_changed_input_beside_a_question_still_counts(repo: Path, last_review) -> None:
    _ready_with_p2_on_data(repo)
    _open_on_p2("--kind", "approval", "--status", "needs_user")
    (repo / "data.csv").write_text("2\n")

    assert [last_review().split(":")[0] for _ in range(3)] == ["fail", "fail", "blocked"]


def test_a_refused_check_beside_ones_the_cap_cut_still_counts(repo: Path, monkeypatch) -> None:
    # The agent can replace a check that an unattended run refuses.
    _ready_for_final_review(repo, P2=REFUSED)
    monkeypatch.setattr(runtime, "DEFAULT_RERUN_CAP_SECONDS", 0.0)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    assert _fails("phase", "review", "P4").startswith("fail:")


# --- the goal's preconditions run again in the finishing rerun (round-4 task 4) ------- #
def test_a_precondition_that_no_longer_holds_blocks_the_finishing_accept(repo: Path) -> None:
    (repo / "sales.csv").write_text("1\n")
    _ok("assess", "precondition", "test -f sales.csv", "--for", "are the sales here?")
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    (repo / "sales.csv").unlink()

    out = _fails("phase", "accept", "P4")

    assert "would finish the goal" in out
    assert "are the sales here?" in out and "`test -f sales.csv` failed" in out
    assert load_active_snapshot(repo).status == "active"


def test_a_precondition_that_no_longer_holds_fails_goals_finish(repo: Path) -> None:
    (repo / "sales.csv").write_text("1\n")
    _ok("assess", "precondition", "test -f sales.csv", "--for", "are the sales here?")
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")
    (repo / "sales.csv").unlink()

    out = _fails("finish")

    assert "are the sales here?" in out and "`test -f sales.csv` failed" in out


def _follow(advice: str) -> list[str]:
    """Run each `goals ...` command that the advice names after "in a watched session"."""
    commands = re.findall(r"`goals ([^`]+)`", advice.split("in a watched session", 1)[1])
    for command in commands:
        _ok(*command.split())
    return commands


@pytest.mark.parametrize("finishing", ["P4", "P2"])
@pytest.mark.parametrize("attempts", [1, 2])
def test_the_advice_for_a_refused_precondition_finishes_the_goal(
    repo: Path, monkeypatch, finishing: str, attempts: int
) -> None:
    _ok("assess", "precondition", REFUSED, "--for", "is the source online?")
    for phase_id in CRITERIA:
        _record(repo, phase_id, PLAIN)
        _ok("phase", "verify", phase_id)
        _ok("phase", "review", phase_id)
        if phase_id != finishing:
            _ok("phase", "accept", phase_id)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    for _ in range(attempts):
        advice = _fails("phase", "accept", finishing)
    assert "an unattended run refuses it" in advice
    monkeypatch.delenv("GOALS_UNATTENDED")

    assert _follow(advice)

    assert load_active_snapshot(repo).status == "complete"


def test_a_watched_accept_says_a_precondition_was_refused_not_timed_out(
    repo: Path, monkeypatch
) -> None:
    _ok("assess", "precondition", REFUSED, "--for", "is the source online?")
    _ready_for_final_review(repo)
    _ok("phase", "review", "P4")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    _fails("phase", "accept", "P4")
    monkeypatch.delenv("GOALS_UNATTENDED")

    out = _fails("phase", "accept", "P4")

    assert "an unattended run refused it" in out
    assert "timed out" not in out
    assert "`goals phase review P4` and `goals phase accept P4` again" in out
    _ok("phase", "review", "P4")
    _ok("phase", "accept", "P4")


def test_the_advice_of_an_unattended_finish_on_a_complete_goal_works(
    repo: Path, monkeypatch
) -> None:
    _ok("assess", "precondition", REFUSED, "--for", "is the source online?")
    for phase_id in CRITERIA:
        _accept(repo, phase_id)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    advice = _fails("finish")
    monkeypatch.delenv("GOALS_UNATTENDED")

    (line,) = [line for line in advice.splitlines() if "is the source online?" in line]
    assert _follow(line) == ["finish"]
