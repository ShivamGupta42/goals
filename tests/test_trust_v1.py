import hashlib
import json
from pathlib import Path

import pytest

from goals.audit import build_audit_report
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
from goals.runtime import append_event, create_goal, default_phases, run_gate, verify_phase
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
