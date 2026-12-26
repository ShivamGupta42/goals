import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals import run_command
from goals.audit import _legacy_event_warnings, build_audit_report
from goals.cli import app
from goals.dashboard import render_dashboard
from goals.models import (
    Event,
    EventType,
    Evidence,
    GateVerdict,
    GoalSnapshot,
    UserMessage,
    Verification,
    WorktreeLease,
)
from goals.phase_workflows import record_phase_evidence
from goals.runtime import (
    _goal_updated_at,
    _refused_prefix,
    _stop_tree,
    append_event,
    create_goal,
    default_phases,
    load_active_snapshot,
    run_gate,
    verify_phase,
)
from goals.storage import EventStore, GoalsError
from goals.workflows import check_workflow


def _snapshot(goal_id: str = "demo") -> GoalSnapshot:
    return GoalSnapshot(
        goal_id=goal_id,
        objective="Demo goal",
        topology=WorktreeLease(
            base_repo="/repo", base_branch="main", worktree_path="/wt", branch="goal/demo"
        ),
        phases=default_phases("Demo goal"),
        current_phase="P1",
    )


def test_event_append_adds_trace_and_phase_cause(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "goal")
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.GOAL_CREATED,
            payload={"snapshot": _snapshot().model_dump()},
        )
    )
    store.append(
        Event(goal_id="demo", event_type=EventType.PHASE_STARTED, payload={"phase_id": "P1"})
    )
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.PHASE_EVIDENCE,
            payload={"phase_id": "P1", "evidence": Evidence().model_dump()},
        )
    )

    events = store.read_events()

    assert events[0].trace_id == "demo"
    assert events[0].actor == "goals-cli"
    assert events[1].caused_by == events[0].event_id
    assert events[2].caused_by == events[1].event_id


def test_phase_evidence_without_started_phase_falls_back_to_previous_event(
    tmp_path: Path,
) -> None:
    store = EventStore(tmp_path / "goal")
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.GOAL_CREATED,
            payload={"snapshot": _snapshot().model_dump()},
        )
    )
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.PHASE_EVIDENCE,
            payload={"phase_id": "P1", "evidence": Evidence().model_dump()},
        )
    )

    events = store.read_events()

    assert events[1].caused_by == events[0].event_id


def test_strict_audit_reports_dangling_cause(tmp_path: Path) -> None:
    goal_dir = tmp_path / "goal"
    store = EventStore(goal_dir)
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.GOAL_CREATED,
            payload={"snapshot": _snapshot().model_dump()},
        )
    )
    bad = Event(
        goal_id="demo",
        event_type=EventType.PHASE_STARTED,
        caused_by="missing-event",
        payload={"phase_id": "P1"},
    )
    with (goal_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(bad.model_dump_json() + "\n")

    report = build_audit_report(goal_dir, worktree=tmp_path, strict=True)

    assert not report.passed
    assert report.dangling_causes == [f"{bad.event_id} caused_by=missing-event"]


def test_phase_verify_records_output_and_artifact_hashes(tmp_path: Path) -> None:
    create_goal("Trust proof", tmp_path, workspace="in_place")
    proof = tmp_path / "proof.txt"
    proof.write_text("proof\n", encoding="utf-8")
    snapshot = append_event(
        tmp_path,
        Event(
            goal_id="trust-proof",
            event_type=EventType.PHASE_EVIDENCE,
            payload={
                "phase_id": "P1",
                "evidence": Evidence(
                    changed_files=["proof.txt"],
                    verifications=[
                        Verification(covers="proof exists", command="printf 'verified\\n'")
                    ],
                ).model_dump(),
            },
        ),
    )

    verify_phase(tmp_path, "P1")
    goal_dir = tmp_path / ".agent-workflow" / "goals" / snapshot.goal_id
    verified = EventStore(goal_dir).snapshot().phases[0].evidence

    assert verified is not None
    assert verified.verifications[0].exit_code == 0
    assert verified.verifications[0].output_sha256 == hashlib.sha256(b"verified\n").hexdigest()
    assert verified.artifacts[0].path == "proof.txt"
    assert verified.artifacts[0].sha256 == hashlib.sha256(b"proof\n").hexdigest()


def test_strict_audit_fails_when_hashed_artifact_changes(tmp_path: Path) -> None:
    create_goal("Trust proof", tmp_path, workspace="in_place")
    proof = tmp_path / "proof.txt"
    proof.write_text("proof\n", encoding="utf-8")
    snapshot = append_event(
        tmp_path,
        Event(
            goal_id="trust-proof",
            event_type=EventType.PHASE_EVIDENCE,
            payload={
                "phase_id": "P1",
                "evidence": Evidence(
                    changed_files=["proof.txt"],
                    verifications=[Verification(covers="proof exists", command="true")],
                ).model_dump(),
            },
        ),
    )
    verify_phase(tmp_path, "P1")
    proof.write_text("changed\n", encoding="utf-8")
    goal_dir = tmp_path / ".agent-workflow" / "goals" / snapshot.goal_id

    report = build_audit_report(goal_dir, worktree=tmp_path, strict=True)

    assert not report.passed
    assert len(report.artifact_mismatches) == 1
    mismatch = report.artifact_mismatches[0]
    assert mismatch.path == "proof.txt"
    assert mismatch.reason == "sha256 mismatch"
    assert mismatch.expected_sha256 == hashlib.sha256(b"proof\n").hexdigest()
    assert mismatch.actual_sha256 == hashlib.sha256(b"changed\n").hexdigest()


def test_dashboard_shows_lineage_diagnostic_when_chain_is_unavailable(tmp_path: Path) -> None:
    snapshot = _snapshot()
    snapshot.topology.worktree_path = str(tmp_path)
    output = tmp_path / "dashboard.html"
    event = Event(
        goal_id="demo",
        event_type=EventType.GOAL_CREATED,
        payload={"snapshot": snapshot.model_dump()},
    )

    render_dashboard(snapshot, output, events=[event])

    html = output.read_text(encoding="utf-8")
    assert "Lineage" in html
    assert "unavailable" in html
    assert "No events found for phase: P1" in html


def test_audit_reports_a_legacy_event_that_holds_a_raw_line_separator(tmp_path: Path) -> None:
    goal_dir = tmp_path / "goal"
    store = EventStore(goal_dir)
    store.append(
        Event(
            goal_id="demo",
            event_type=EventType.GOAL_CREATED,
            payload={"snapshot": _snapshot().model_dump()},
        )
    )
    legacy = {
        "event_id": "evt-legacy",
        "goal_id": "demo",
        "event_type": "phase_started",
        "payload": {"phase_id": "P1", "note": "a\u2028b"},
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    with (goal_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(legacy, ensure_ascii=False) + "\n")

    report = build_audit_report(goal_dir, worktree=tmp_path)

    assert any("evt-legacy is a legacy event missing actor, trace_id" in w for w in report.warnings)


def test_goal_check_runs_on_a_log_that_holds_a_raw_line_separator(tmp_path: Path) -> None:
    create_goal("Separator check", tmp_path, workspace="in_place")
    snapshot = append_event(
        tmp_path,
        Event(
            goal_id="separator-check",
            event_type=EventType.USER_MESSAGE_RECORDED,
            payload={"message": UserMessage(text="pasted\u2028text", session_id="s").model_dump()},
        ),
    )
    events_path = tmp_path / ".agent-workflow" / "goals" / snapshot.goal_id / "events.jsonl"
    assert "\u2028" in events_path.read_text(encoding="utf-8")

    report = check_workflow(tmp_path)

    assert report.snapshot.user_messages[-1].text == "pasted\u2028text"


# --------------------------------------------------------------------------- #
# One id, one check: a repeated verification id must never hide a failure
# --------------------------------------------------------------------------- #
def _three_checks(root: Path, ids: list[str]) -> Evidence:
    """Checks that fail, fail and pass, each covering one P1 criterion."""
    snapshot = create_goal("Repeated ids", root, workspace="in_place")
    criteria = snapshot.phases[0].acceptance_criteria
    assert len(criteria) == 3
    return Evidence(
        acceptance_met=criteria,
        verifications=[
            Verification(verification_id=i, covers=c, command=command)
            for i, c, command in zip(ids, criteria, ["false", "false", "true"])
        ],
    )


def _append(root: Path, event_type: EventType, payload: dict) -> GoalSnapshot:
    return append_event(
        root,
        Event(
            goal_id="repeated-ids", event_type=event_type, payload={"phase_id": "P1", **payload}
        ),
    )


def _replayed_flags(root: Path, ids: list[str], passed: list[bool]) -> list[bool]:
    """Replay a log as an older Goals wrote it: evidence, then one result per check."""
    _append(root, EventType.PHASE_EVIDENCE, {"evidence": _three_checks(root, ids).model_dump()})
    results = [
        {"verification_id": i, "ran": True, "passed": ok, "exit_code": 0 if ok else 1}
        for i, ok in zip(ids, passed)
    ]
    snapshot = _append(root, EventType.PHASE_VERIFIED, {"verifications": results})
    assert snapshot.phases[0].evidence is not None
    return [v.passed for v in snapshot.phases[0].evidence.verifications]


@pytest.mark.parametrize(
    "passed", [[False, False, True], [True, False, True], [True, True, False]]
)
def test_replay_of_a_repeated_id_keeps_the_failed_result(
    tmp_path: Path, passed: list[bool]
) -> None:
    assert _replayed_flags(tmp_path, ["V-same"] * 3, passed) == [False, False, False]
    assert run_gate(tmp_path, "P1").verdict != GateVerdict.PASS


def test_replay_of_a_repeated_id_passes_only_when_every_result_passed(tmp_path: Path) -> None:
    assert _replayed_flags(tmp_path, ["V-same"] * 3, [True, True, True]) == [True, True, True]


def test_replay_of_distinct_ids_keeps_each_result(tmp_path: Path) -> None:
    flags = _replayed_flags(tmp_path, ["V-a", "V-b", "V-c"], [False, False, True])
    assert flags == [False, False, True]


def test_recording_refuses_repeated_verification_ids(tmp_path: Path) -> None:
    evidence = _three_checks(tmp_path, ["V-same", "V-other", "V-same"])

    with pytest.raises(GoalsError, match="V-same.*its own") as error:
        record_phase_evidence(tmp_path, "P1", evidence)

    assert "V-other" not in str(error.value)
    goal_dir = tmp_path / ".agent-workflow" / "goals" / "repeated-ids"
    assert EventStore(goal_dir).snapshot().phases[0].evidence is None


def test_verify_refuses_recorded_evidence_that_repeats_an_id(tmp_path: Path) -> None:
    evidence = _three_checks(tmp_path, ["V-same"] * 3)
    evidence.verifications[0].command = "touch ran.txt"
    _append(tmp_path, EventType.PHASE_EVIDENCE, {"evidence": evidence.model_dump()})

    with pytest.raises(GoalsError, match="V-same.*its own"):
        verify_phase(tmp_path, "P1")

    assert not (tmp_path / "ran.txt").exists()


def test_a_check_that_prints_a_bad_byte_is_still_recorded(tmp_path: Path) -> None:
    create_goal("Repeated ids", tmp_path, workspace="in_place")
    evidence = Evidence(verifications=[Verification(covers="P1.C1", command="printf '\\377'")])
    _append(tmp_path, EventType.PHASE_EVIDENCE, {"evidence": evidence.model_dump()})

    verify_phase(tmp_path, "P1")

    goal_dir = tmp_path / ".agent-workflow" / "goals" / "repeated-ids"
    recorded = EventStore(goal_dir).snapshot().phases[0].evidence
    assert recorded is not None
    assert (recorded.verifications[0].ran, recorded.verifications[0].passed) == (True, True)


# --------------------------------------------------------------------------- #
# A check that is cut short leaves nothing running
# --------------------------------------------------------------------------- #
HELPER = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         start_new_session="detached" in sys.argv)
with open("pids.tmp", "w") as out:
    out.write(f"{os.getpid()} {child.pid}")
os.replace("pids.tmp", "pids.txt")
time.sleep(60)
"""


def _record_command(root: Path, command: str) -> None:
    create_goal("Repeated ids", root, workspace="in_place")
    evidence = Evidence(verifications=[Verification(covers="P1.C1", command=command)])
    _append(root, EventType.PHASE_EVIDENCE, {"evidence": evidence.model_dump()})


def _record_helper(root: Path, arguments: str) -> None:
    (root / "helper.py").write_text(HELPER, encoding="utf-8")
    _record_command(root, f"{shlex.quote(sys.executable)} helper.py {arguments}")


def _pids(root: Path) -> list[int]:
    path = root / "pids.txt"
    return [int(pid) for pid in path.read_text().split()] if path.exists() else []


def _running(pid: int) -> bool:
    shown = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return shown.stdout.strip()[:1] not in {"", "Z"}  # Z: ended, waiting to be reaped


def _kill_all(pids: list[int]) -> None:
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


posix_only = pytest.mark.skipif(os.name != "posix", reason="process trees are stopped on POSIX only")


@posix_only
@pytest.mark.parametrize(
    "arguments",
    [">/dev/null 2>&1", "", "detached"],
    ids=["redirected", "holds the pipe", "child in its own session"],
)
def test_a_check_that_times_out_leaves_no_process(tmp_path: Path, arguments: str) -> None:
    _record_helper(tmp_path, arguments)
    try:
        started = time.monotonic()
        [result] = verify_phase(tmp_path, "P1", timeout=2)
        elapsed = time.monotonic() - started

        assert len(_pids(tmp_path)) == 2
        assert [pid for pid in _pids(tmp_path) if _running(pid)] == []
        assert elapsed < 5
        assert (result["ran"], result["passed"], result["exit_code"]) == (True, False, None)
        assert result["output_excerpt"] == "timed out after 2s"
        assert result["output_sha256"] == hashlib.sha256(b"timed out after 2s").hexdigest()
    finally:
        _kill_all(_pids(tmp_path))


@posix_only
def test_a_process_that_left_the_tree_cannot_hold_up_the_result(tmp_path: Path) -> None:
    _record_helper(tmp_path, "&")  # the shell ends at once, so the helper's parent is pid 1
    try:
        started = time.monotonic()
        [result] = verify_phase(tmp_path, "P1", timeout=2)

        assert time.monotonic() - started < 5
        assert result["output_excerpt"] == "timed out after 2s"
        # Not found, and it held the pipe. It is still in the caller's group, which an
        # unattended run stops when the session ends.
        assert [os.getpgid(pid) for pid in _pids(tmp_path)] == [os.getpgrp()] * 2
    finally:
        _kill_all(_pids(tmp_path))


@posix_only
def test_a_check_runs_in_the_callers_process_group_and_session(tmp_path: Path) -> None:
    """An unattended run stops a session by its group, so a check must not leave it."""
    script = "import os; print(os.getpgid(0), os.getsid(0))"
    _record_command(tmp_path, f"{shlex.quote(sys.executable)} -c '{script}'")

    [result] = verify_phase(tmp_path, "P1")

    assert result["output_excerpt"] == f"{os.getpgrp()} {os.getsid(0)}"


@posix_only
def test_a_timeout_still_stops_the_check_when_ps_cannot_run(tmp_path: Path, monkeypatch) -> None:
    _record_command(tmp_path, "echo $$ > pids.txt; exec sleep 60")

    def no_ps(_root: int) -> list[int]:
        raise FileNotFoundError("ps")

    monkeypatch.setattr("goals.runtime._process_tree", no_ps)
    try:
        [result] = verify_phase(tmp_path, "P1", timeout=1)

        assert result["output_excerpt"] == "timed out after 1s"
        assert [_running(pid) for pid in _pids(tmp_path)] == [False]
    finally:
        _kill_all(_pids(tmp_path))


@posix_only
def test_an_interrupted_check_leaves_no_process(tmp_path: Path, monkeypatch) -> None:
    _record_helper(tmp_path, ">/dev/null 2>&1")

    real = subprocess.Popen.communicate

    def interrupted(proc, *args, **kwargs):
        if "helper.py" not in str(proc.args):
            return real(proc, *args, **kwargs)  # git, asked before the check starts
        deadline = time.monotonic() + 10
        while not _pids(tmp_path) and time.monotonic() < deadline:
            time.sleep(0.02)
        raise KeyboardInterrupt

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess.Popen, "communicate", interrupted)
            with pytest.raises(KeyboardInterrupt):
                verify_phase(tmp_path, "P1")

        assert len(_pids(tmp_path)) == 2
        assert [pid for pid in _pids(tmp_path) if _running(pid)] == []
    finally:
        _kill_all(_pids(tmp_path))


@posix_only
@pytest.mark.parametrize("gone_after", [0.4, 60])
def test_the_wait_counts_a_process_it_may_not_signal_as_still_there(
    monkeypatch, gone_after: float
) -> None:
    other = 2**31 - 2
    started = time.monotonic()
    real_kill = os.kill

    def kill(pid: int, number: int) -> None:
        if pid != other:
            real_kill(pid, number)
        elif time.monotonic() - started < gone_after:
            raise PermissionError
        else:
            raise ProcessLookupError

    monkeypatch.setattr("goals.runtime.os.kill", kill)
    monkeypatch.setattr("goals.runtime._process_tree", lambda root: [root, other])
    with subprocess.Popen(["sleep", "60"]) as proc:
        _stop_tree(proc)

    waited = time.monotonic() - started
    assert min(gone_after, 2) <= waited < min(gone_after, 2) + 1


def test_a_finished_check_records_its_exit_code_and_the_end_of_its_output(tmp_path: Path) -> None:
    (tmp_path / "talk.py").write_text(
        "import sys\nprint('o' * 700)\nprint('e' * 10, file=sys.stderr)\nsys.exit(3)\n"
    )
    _record_command(tmp_path, f"{shlex.quote(sys.executable)} talk.py")

    [result] = verify_phase(tmp_path, "P1")

    whole = "o" * 700 + "\n" + "e" * 10 + "\n"
    assert (result["ran"], result["passed"], result["exit_code"]) == (True, False, 3)
    assert result["output_excerpt"] == whole.strip()[-600:]
    assert result["output_sha256"] == hashlib.sha256(whole.encode()).hexdigest()


def test_a_check_that_cannot_start_is_recorded_as_not_run(tmp_path: Path, monkeypatch) -> None:
    _record_command(tmp_path, "true")
    snapshot = load_active_snapshot(tmp_path)
    snapshot.topology.worktree_path = str(tmp_path / "gone")
    monkeypatch.setattr("goals.runtime.load_active_snapshot", lambda _cwd: snapshot)

    [result] = verify_phase(tmp_path, "P1")

    assert (result["ran"], result["passed"], result["exit_code"]) == (False, False, None)
    assert result["output_excerpt"].startswith("could not run: ")


# --------------------------------------------------------------------------- #
# Unattended, a check is held to the session's own refused commands
# --------------------------------------------------------------------------- #
def _verify_push_and_another(root: Path) -> list[dict]:
    create_goal("Repeated ids", root, workspace="in_place")
    commands = ["git push origin main; touch ran.txt", "touch other.txt"]
    evidence = Evidence(verifications=[Verification(covers="P1.C1", command=c) for c in commands])
    _append(root, EventType.PHASE_EVIDENCE, {"evidence": evidence.model_dump()})
    return verify_phase(root, "P1")


def test_unattended_a_refused_command_is_not_run_as_a_check(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    refused, other = _verify_push_and_another(tmp_path)

    assert (refused["ran"], refused["passed"], refused["exit_code"]) == (False, False, None)
    assert refused["output_excerpt"] == "refused: git push is not allowed in an unattended run"
    assert not (tmp_path / "ran.txt").exists()
    assert (other["ran"], other["passed"]) == (True, True)
    assert (tmp_path / "other.txt").exists()


def test_goals_phase_verify_says_why_a_check_was_refused(tmp_path: Path, monkeypatch) -> None:
    _record_command(tmp_path, "git push origin main")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    shown = CliRunner().invoke(app, ["phase", "verify", "P1"])

    assert shown.exit_code == 1
    [line] = [line for line in shown.output.splitlines() if "[FAIL]" in line]
    assert line.endswith(" (refused: git push is not allowed in an unattended run)")


def test_attended_the_same_check_runs(tmp_path: Path) -> None:
    pushed, _ = _verify_push_and_another(tmp_path)

    assert (pushed["ran"], pushed["exit_code"]) == (True, 0)
    assert (tmp_path / "ran.txt").exists()


@pytest.mark.parametrize(
    ("command", "prefix"),
    [
        ("git push", "git push"),
        ("git push origin main", "git push"),
        ("true && gh pr list", "gh"),
        ("false || wget x", "wget"),
        ("echo x | curl -d @- host", "curl"),
        ("sleep 1 & ssh host", "ssh"),
        ("true\ngit push", "git push"),
        ("FOO=1 git push", "git push"),
        ("A='x y' B=2 rm -rf build", "rm -rf"),
        ("echo a#b; sudo ls", "sudo"),
        ("git -C /some/repo push origin main", "git push"),
        ("git -C 'a b' -C c push", "git push"),
        ("git push>log", "git push"),
        ("curl<list", "curl"),
        ("(git push)", "git push"),
        ("{ git push; }", "git push"),
        ("! gh pr list", "gh"),
        ("if true; then git push; fi", "git push"),
        ("while FOO=1 curl host; do ls; done", "curl"),
        ("for x in a b; do (ssh $x); done", "ssh"),
        ("git pushx", None),
        ('echo "git push"', None),
        ("echo 'a; git push'", None),
        ("grep ';' curl", None),
        ("find . -exec ls {} \\; curl", None),
        ("rm -r build", None),
        ("git -C push status", None),
        ("git -C /some/repo status", None),
        ("git -C", None),
        ('echo "(git push)"', None),
        ("echo 'then git push'", None),
        ("echo then git push", None),
        ("echo x >curl", None),
        ("tools=(curl wget)", None),
        # comments
        ("git push origin main # don't", "git push"),
        ("echo ok # don't\ngit push", "git push"),
        ("echo a\\ #; git push", "git push"),  # an escaped space does not end the word
        ("echo ok # git push", None),
        ("# a; git push", None),
        ("echo ok;# $(git push)", None),
        # command substitution
        ("echo $(git push)", "git push"),
        ('x="$(git push)"', "git push"),
        ("x=$(git push)", "git push"),
        ("echo `git push`", "git push"),
        ('echo "a `gh pr list` b"', "gh"),
        ('echo "$(echo "$(ls; git push)")"', "git push"),
        ("echo `echo \\`curl host\\``", "curl"),
        ("echo $(ls # it's)\n) && git push", "git push"),
        ("echo $((1 + (2 * 3))) $(ls) && ssh host", "ssh"),
        ("echo '$(git push)'", None),
        ("echo '`git push`'", None),
        ("echo \\`git push\\`", None),
        ('echo "$(echo "git push")"', None),
        ("$(ls) git push", None),
        # parameter expansion
        ("echo ${x:- #}; git push", "git push"),
        ("echo ${x:-$(git push)}", "git push"),
        ("echo ${x:-`git push`}", "git push"),
        ("echo ${x:-${y:- #}}; git push", "git push"),
        ("echo \"${x:-'}\"; git push #'", "git push"),  # in double quotes, ' is only text
        ("echo ${x:-'}'}; git push", "git push"),
        ("echo ${x:-a}", None),
        ("echo ${#x}", None),
        ("echo ${x:-a; git push}", None),
        # a wrapper before the command
        ("time git push", "git push"),
        ("time -p git push", "git push"),
        ("command curl host", "curl"),
        ("exec -a name gh pr list", "gh"),
        ("nohup git push", "git push"),
        ("nice -n 5 git push", "git push"),
        ("env A=1 git push", "git push"),
        ("env -i -u HOME A=1 nice time git push", "git push"),
        ("command -v curl", None),  # only asks where it is
        ("time pytest -k curl", None),
        ("env", None),
        # a redirect before it
        (">log git push", "git push"),
        ("2>&1 git push", "git push"),
        ("2>/dev/null <in git push", "git push"),
        ("ls 2>&1 & git push", "git push"),
        (">|log git push", "git push"),
        ("2>| log curl host", "curl"),
        ("echo \\>|git push", "git push"),  # an escaped > is text, so the | cuts
        ("ls >|log", None),
        ("env -uSHELL -u S pytest", None),
        ("echo ${x:-'a'} ${x='b'} ${x[1]+'c'} ${1?'d'}", None),
        ("echo \\>& git push", "git push"),  # an escaped > is text, so the & cuts
        ("pytest -q >curl 2>&1", None),
        # timeout and its duration
        ("timeout 5 git push", "git push"),
        ("timeout -s KILL 5 git push", "git push"),
        ("timeout --signal=KILL -k 2 --foreground 5 git push", "git push"),
        ("timeout 5 >log git push", "git push"),  # after a space, 5 is no file number
        ("(2>log timeout 5 2>&1 git push)", "git push"),
        ("(>log git push)", "git push"),
        ("timeout 60 pytest -q", None),
        # here-documents: the body is not read as shell text
        ("cat <<'EOF'\n'odd\nEOF", None),
        ('cat <<"E F" >out\n# ` $( "\nE F\n', None),
        ("cat <<\\EOF\n$(git push)\nEOF", None),
        ("python - <<'EOF'\nx = \"git push\"\n# don't git push\n\"curl\"\nEOF", None),
        ("cat <<EOF\nrun: sh -c 'make test'\nsh -c 'make test'\nEOF", None),
        # No command of these checks is a shell, so nothing here can run the body: it is data,
        # and a line of it that looks like a refused command does not count.
        ("cat <<EOF\ngit push\nEOF", None),
        ("cat <<EOF\ncurl = fetch()\nEOF", None),
        ("python3 - <<'PY'\nssh = connect()\nPY", None),
        ("cat <<-EOF\n\tgit push\n\tEOF", None),
        ("x=$(cat <<'EOF'\ngit push )\nEOF\n)", None),
        ("command -v sh; cat <<EOF\ngit push\nEOF", None),
        ("cat <<EOF\nenv -S x\nEOF", None),
        # With a shell anywhere in the check, each line is judged as a possible command.
        ("cat <<EOF >x; timeout 5 /bin/ksh x\ngit push\nEOF", "git push"),
        ("cat <<EOF >x\ngit push\nEOF\nsource ./x", "git push"),
        ('eval "$(cat <<EOF\ngit push\nEOF\n)"', "git push"),
        ("sh -c 'cat <<EOF >x\ngit push\nEOF'; ./x", "git push"),
        ("sh -c 'cat' <<EOF\ngit push\nEOF", "git push"),
        ("cat <<EOF | sh\ngit push\nEOF", "git push"),
        ("cat <<'EOF' | sh\nit's\nls && env A=1 /usr/bin/curl host\nEOF", "curl"),
        ("cat <<'EOF' | sh\n2>&1 git push\nEOF", "git push"),
        ("{ sh; } <<EOF\ngit push\nEOF", "git push"),
        ("sh -c sh <<EOF\ngit push\nEOF", "git push"),
        (". /dev/stdin <<EOF\ngit push\nEOF", "git push"),
        ("echo $((1 << 2))", None),
        ("cat <<< 'git push'", None),
        ("grep '^a[' <<EOF\na[\nEOF", None),
        # but not what comes after it, or on its first line
        ("cat <<EOF\nbody\nEOF\ngit push", "git push"),
        ("cat <<'EOF'\n'\nEOF\ngit push #'", "git push"),
        ("cat <<A <<B\na 'b\nA\nb\nB\ncurl host", "curl"),
        ("cat <<EOF; git push\nbody\nEOF", "git push"),
        ("<<-  EOF git push\nbody\nEOF", "git push"),
        ("cat <<EOF # don't\nbody\nEOF\ngit push", "git push"),
        ("cat <<< EOF\ngit push\nEOF", "git push"),
        # and the shell runs a substitution in the body when no part of the delimiter is quoted
        ("cat <<EOF\nit's $(git push)\nEOF", "git push"),
        ("cat <<EOF\n\\$(git push)\nEOF", None),
        # a shell reads its body as commands
        ("sh <<EOF\ngit push\nEOF", "git push"),
        ("/bin/bash -s x <<'EOF'\nls; git push\nEOF", "git push"),
        ("sh <<EOF $(ls)\necho \\$(git push)\nEOF", "git push"),
        ("sh <<EOF\nls\nEOF", None),
        # arithmetic: << is a shift there
        ("((1 << 2))", None),
        ("((1|1<<2))", None),
        ("if ((x <<= (1 + 2))); then ls; fi", None),
        ("echo $((1|1<<2)) $(((1 << 2) + 1))", None),
        ("((1<<true))\ngit push\ntrue", "git push"),
        ("((1<<true))\nsh -c 'git push'\ntrue", "git push"),
        ("((1 << $(git push)))", "git push"),
        ("((1 #$(git push)))", "git push"),  # and # starts no comment there
        ("echo $((1 #$(git push)))", "git push"),
        # but these are nested subshells
        ("((git push); true)", "git push"),
        ("((# don't\ngit push); true)", "git push"),
        ("echo $((cat <<EOF\nit's\nEOF\n); git push)", "git push"),
        # git's own options
        ("git --no-pager push", "git push"),
        ("git -c a.b=c --git-dir=x --work-tree=y -C z push", "git push"),
        ("git --git-dir x push", "git push"),
        ("git --no-pager log push", None),
        # a path to the program
        ("/usr/bin/curl host", "curl"),
        ("/bin/rm -rf build", "rm -rf"),
        ("ls /usr/bin/curl", None),
        # a shell given its text
        ("sh -c 'git push'", "git push"),
        ("/bin/bash -o pipefail -ec 'ls | (gh pr list)'", "gh"),
        ("zsh -c \"dash -c 'curl host'\"", "curl"),
        ("sh -c 'ls' curl", None),
        ("sh curl", None),
        # uv run
        ("uv run goals run", "goals run"),
        ("uv run -q --with x -- goals run", "goals run"),
        ("uv --directory d run goals run", "goals run"),
        ("uv run goals check", None),
        ("uv run pytest -k curl", None),
        # The push would never run here. It is refused all the same: the screen refuses a
        # check that holds a refused command anywhere, and does not work out what will run.
        ("if true; then test -f README.md; else git push; fi", "git push"),
    ],
)
def test_the_refused_command_a_check_holds(command: str, prefix: str | None) -> None:
    assert _refused_prefix(command) == prefix


@pytest.mark.parametrize(
    "command",
    [
        "echo 'open",
        'echo "open',
        "echo $(ls",
        "echo `ls",
        "ls \\",
        "$(" * 5000,
        "echo ${x",
        "sh -c \"echo 'a\"",
        "cat <<EOF\nbody",
        "cat <<EOF",
        "echo $(cat <<EOF)",
        "sh <<EOF\necho 'a\nEOF",
        "cat <<EOF\nbody\\\nEOF\nEOF",  # the line before goes on, so this EOF is text
        "cat <<EOF\nEO\\\nF\nsh -c 'git push'\nEOF",  # and here the first two lines end it
        # bash and dash do not agree on where these bodies end, or that there is one
        "cat <<$'E'\nE\ngit push\n$E",
        'cat <<$"E"\nE\ngit push\n$E',
        "a[1<<true]=x\ngit push\ntrue",
        "echo $[1 <<true]\ngit push\ntrue",
    ],
)
def test_unattended_a_check_that_cannot_be_read_is_refused(
    tmp_path: Path, monkeypatch, command: str
) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    _record_command(tmp_path, f"touch ran.txt\n{command}")

    [result] = verify_phase(tmp_path, "P1")

    assert (result["ran"], result["passed"], result["exit_code"]) == (False, False, None)
    assert result["output_excerpt"].startswith("refused: the command cannot be read")
    assert not (tmp_path / "ran.txt").exists()


@pytest.mark.parametrize(
    "command",
    [
        "env -S 'git push'",
        "env -S'git push'",
        "env -iS 'git push'",
        "env -u HOME -S 'git push'",
        "nice /usr/bin/env --split-string 'git push'",
        "env --split-string='git push'",
        "echo \"${x#'}\"; git push #'\"",
        "echo \"${x##'}\"; git push #'\"",
        "echo \"${x%'}\"; git push #'\"",
        "echo \"${x%%'}\"; git push #'\"",
        "echo \"${x/'}\"; git push #'\"",
        "echo \"${x#${y:-'}}\"; git push #'\"",
        "echo ${x#'a'}",
        # A backslash-newline anywhere: a shell joins the lines (round 4; these were read
        # as `git push` before, and are refused all the same).
        "git \\\n  push",
        "echo ok # note \\\ngit push",
        "cat <<'EOF' | sh\ngit \\\n  push\nEOF",
        "cat <<'EOF' | sh\nls \\\\\ngit push\nEOF",
    ],
)
def test_a_form_that_is_easily_misread_counts_as_unreadable(command: str) -> None:
    with pytest.raises(ValueError):
        _refused_prefix(command)


def test_unattended_an_ordinary_check_still_runs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    _record_command(tmp_path, "echo ${unset_here:-default} 2>&1")

    [result] = verify_phase(tmp_path, "P1")

    assert (result["ran"], result["passed"], result["output_excerpt"]) == (True, True, "default")


@pytest.mark.parametrize("command", ["((1 << 2))", "echo $((1 << 2))", "((1|1<<2))"])
def test_unattended_a_shift_is_not_refused(tmp_path: Path, monkeypatch, command: str) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    _record_command(tmp_path, command)

    [result] = verify_phase(tmp_path, "P1")

    assert result["ran"] is True  # whether it passes is up to the shell: dash has no `((`


def test_unattended_a_here_document_with_a_lone_quote_still_runs(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")
    _record_command(tmp_path, "cat <<'EOF'\n'odd\nEOF")

    [result] = verify_phase(tmp_path, "P1")

    assert (result["ran"], result["passed"], result["output_excerpt"]) == (True, True, "'odd")


def test_attended_a_check_with_an_open_quote_is_still_run(tmp_path: Path) -> None:
    _record_command(tmp_path, "touch ran.txt\necho 'open")

    [result] = verify_phase(tmp_path, "P1")

    assert (result["ran"], result["passed"]) == (True, False)
    assert (tmp_path / "ran.txt").exists()


def test_the_refused_commands_come_from_the_sessions_deny_list(monkeypatch) -> None:
    assert _refused_prefix("npm publish --tag x") is None
    monkeypatch.setattr(
        run_command, "DENIED_TOOLS", (*run_command.DENIED_TOOLS, "Bash(npm publish:*)")
    )
    assert _refused_prefix("npm publish --tag x") == "npm publish"


# --------------------------------------------------------------------------- #
# State files that hold JSON, but not an object
# --------------------------------------------------------------------------- #
def test_a_line_that_is_not_an_object_is_no_legacy_event(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('[]\n{"event_id": "evt-old", "event_type": "phase_started"}\n')

    assert _legacy_event_warnings(path) == ["evt-old is a legacy event missing actor, trace_id."]


def test_a_goal_json_that_is_not_an_object_has_no_update_time(tmp_path: Path) -> None:
    (tmp_path / "goal.json").write_text("[]")

    assert _goal_updated_at(tmp_path) == ""
