"""Recorded checks are run again before a goal can finish, whatever the agent declared.

A stale proof is found only for a file the agent named with ``--input``. Running every
recorded check again at the end does not depend on the agent naming anything.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from goals import runtime
from goals.cli import app
from goals.models import Event, EventType, UserMessage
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
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")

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
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")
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


def test_the_agent_cannot_accept_skipped_checks_on_its_own(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")
    _fails("phase", "review", "P4")

    _ok("checkpoint", "record", "P4", "not-rechecked", "--kind", "custom", "--status", "passed")

    assert "not rechecked" in _fails("phase", "review", "P4")


def test_a_yes_covers_only_the_checks_that_were_asked_about(repo: Path, monkeypatch) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")
    _fails("phase", "review", "P4")
    _ask_to_skip()
    _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed", "--unverified")
    _ok("phase", "review", "P4")
    monkeypatch.delenv("GOALS_RERUN_CAP_SECONDS")
    _accept(repo, "P3")  # new checks, so new ids the user never saw
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")

    out = _fails("phase", "review", "P4")

    (finding,) = [line for line in out.splitlines() if "can't finish on them" in line]
    assert f"P3/{_ids('P3')[0]}" in finding
    assert f"P2/{_ids('P2')[0]}" not in finding


def test_an_unverified_yes_does_not_count_in_an_unattended_run(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo)
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")
    _fails("phase", "review", "P4")
    _ask_to_skip()
    _ok("checkpoint", "record", "P4", "not-rechecked", "--status", "passed", "--unverified")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    assert "not rechecked" in _fails("phase", "review", "P4")


def test_a_check_cut_short_by_the_cap_is_not_rechecked_rather_than_failed(
    repo: Path, monkeypatch
) -> None:
    _ready_for_final_review(repo, P1="test ! -f slow.flag || exec sleep 5")
    (repo / "slow.flag").write_text("x\n")
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "1")

    out = _fails("phase", "review", "P4")

    assert f"P1/{_ids('P1')[0]}" in out and "not rechecked" in out
    assert _phase("P1").status == "accepted"


@pytest.fixture
def goals_on_path(tmp_path: Path, monkeypatch) -> None:
    """`goals` inside a check is this checkout's CLI."""
    folder = tmp_path / "bin"
    folder.mkdir()
    shim = folder / "goals"
    shim.write_text(f"#!{sys.executable}\nfrom goals.cli import app\napp()\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_a_healthy_goal_with_a_state_check_finishes(repo: Path, goals_on_path) -> None:
    # True while P2 is being worked on and never again: running it again could only fail.
    _ready_for_final_review(repo, P2="goals check | grep -q 'Current phase: P2'")
    skipped = f"P2/{_ids('P2')[0]}"

    reviewed = _ok("phase", "review", "P4")
    accepted = _ok("phase", "accept", "P4")

    assert "not run again" in reviewed and skipped in reviewed
    assert "not run again" in accepted and skipped in accepted
    assert load_active_snapshot(repo).status == "complete"
    event = _events(EventType.CHECKS_RERUN)[-1]
    assert _ids("P2")[0] in {c["verification_id"] for c in event.payload["state_checks"]}
    report = check_workflow(repo, rerun=True)
    assert report.passed and report.rerun.state_checks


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
        "goals check",
        "goals status",
        "goals brief",
        "goals next --agent claude",
        "goals checkpoint current",
        "goals status | grep pattern",
        "goals check | grep -q 'Status: active'",
        "goals next --agent claude | grep -q 'Current phase: P1'",
        "goals check | grep -qxE 'Status: (active|complete)'",
        "goals check | grep -v -- '-x'",
        "! goals check | grep -q 'needs attention'",
        "GOALS_HOME=/tmp/h goals brief",
        "goals check  # && python3 check.py",
    ],
)
def test_a_lone_read_only_goals_call_is_recognised(command: str) -> None:
    assert reads_goal_state(command)


@pytest.mark.parametrize(
    "command",
    [
        "python3 totals.py && python3 check_report.py",
        "goals status | grep pattern somefile",
        "goals status; python check.py",
        "goals check | python3 check.py",
        "goals check | grep -q x | python3 check.py",
        "goals check | grep -f patterns.txt",
        "goals check | grep -r x",
        "goals check | grep -e x",
        "goals check | grep -m 1 x",
        "goals check | grep",
        "goals check | grep -q *",
        "goals check | grep -q {a,b}",
        "goals check | grep -q $PATTERN",
        "goals check | wc -l",
        "goals check >/dev/null",
        "goals check 2>&1 | grep x",
        "goals check | grep x > out.txt",
        "goals check < in.txt",
        "cd /tmp/x && goals dashboard",
        "test -f a; goals check",
        "goals check || python3 check.py",
        "goals check | grep x && true",
        "goals check\npython3 check.py",
        "goals check & python3 check.py",
        "goals check x#y && python3 check.py",
        'goals status --x "$(python3 check.py)"',
        "goals check `python3 check.py`",
        "(goals check)",
        "goals check 'unbalanced",
        "goals decision record q --choice c",
        "goals phase review P2",
        "goals finish",
        "goals check --rerun",
        "goals check --refresh",
        "goals",
        "goals --help",
        "./goals check",
        "/usr/local/bin/goals check",
        "uv run goals check",
        "python -m goals check",
        "PATH=. goals check",
        "grep -q x .agent-workflow/goals/abc/goal.json",
        "test -s .goals/GOAL.md",
        "python3 check.py | grep x",
        "python3 check.py # goals check",
        "cd goals && pytest",
        "echo goals",
    ],
)
def test_a_command_that_could_check_the_work_is_rerun(command: str) -> None:
    assert not reads_goal_state(command)


def test_every_read_only_goals_command_exists() -> None:
    root = get_command(app)
    for path in READ_ONLY_COMMANDS:
        command = root
        for name in path:
            command = command.commands[name]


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
    monkeypatch.setenv("GOALS_RERUN_CAP_SECONDS", "0")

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
