from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from goals.discovery_notes import render_wants_offer
from goals.models import Evidence, Event, EventType, GateResult, GoalSnapshot, GoalStatus
from goals.proof_inputs import goals_record_refusal, resolve_input, stale_reason
from goals.runtime import (
    append_event,
    last_state_checks,
    load_active_snapshot,
    refuse_repeated_verification_ids,
    run_gate,
    state_checks_note,
    transition_phase,
    verify_phase,
)
from goals.storage import GoalsError
from goals.user_memory import (
    build_goal_memory_digest,
    mark_interview_prompted,
    render_post_goal_interview,
)


@dataclass(frozen=True)
class PhaseVerifyReport:
    results: list[dict]
    #: ``(verification id, why)`` for each check run here that passed and will not count.
    uncounted: tuple[tuple[str, str], ...] = ()

    @property
    def passed_count(self) -> int:
        return sum(1 for result in self.results if result["passed"])

    @property
    def passed(self) -> bool:
        return self.passed_count == len(self.results)


@dataclass(frozen=True)
class PhaseAcceptReport:
    snapshot: GoalSnapshot
    interview: str = ""
    warning: str = ""
    completion_note: str = ""
    memory_digest: str = ""
    skipped_note: str = ""  # on finishing: checks that were not run again


COMPLETION_CRITIQUE_NUDGE = (
    "Goal complete. Optional: run `/goals:critique` (the goals-reflect skill) to "
    "capture lessons into memory and surface cross-goal patterns — worth it if this "
    "goal was painful, stalled, or complex."
)


def start_phase(cwd: Path, phase_id: str) -> GoalSnapshot:
    return transition_phase(cwd, phase_id, "start")


def record_phase_evidence(cwd: Path, phase_id: str, evidence: Evidence) -> GoalSnapshot:
    refuse_repeated_verification_ids(evidence)
    untracked = [v.verification_id for v in evidence.verifications if v.inputs and v.kind != "auto"]
    if untracked:
        raise GoalsError(
            f"Inputs are only tracked for auto checks, not for {', '.join(untracked)}: only "
            "a check the engine runs can record what it read."
        )
    snapshot = load_active_snapshot(cwd)
    worktree = Path(snapshot.topology.worktree_path)
    for raw in [path for v in evidence.verifications for path in v.inputs]:
        # A file that is not there yet is judged when the check runs; a path that could
        # never be hashed would also put a machine path into the portable spec.
        refusal = goals_record_refusal(worktree, raw)
        if refusal:
            raise GoalsError(refusal)
        _, why = resolve_input(worktree, raw)
        if why not in ("", "missing"):
            raise GoalsError(
                f"Input {raw}: {why}. An input is a file inside {worktree}, named relative to it."
            )
    return append_event(
        cwd,
        Event(
            goal_id=snapshot.goal_id,
            event_type=EventType.PHASE_EVIDENCE,
            payload={"phase_id": phase_id, "evidence": evidence.model_dump()},
        ),
    )


def verify_phase_workflow(
    cwd: Path, phase_id: str, inputs: Sequence[str] = ()
) -> PhaseVerifyReport:
    results = verify_phase(cwd, phase_id, inputs=inputs)
    snapshot = load_active_snapshot(cwd)
    worktree = Path(snapshot.topology.worktree_path)
    ran = {result["verification_id"] for result in results if "refused" not in result}
    phase = next(p for p in snapshot.phases if p.phase_id == phase_id)
    uncounted = tuple(
        (check.verification_id, why)
        for check in phase.evidence.verifications
        if check.verification_id in ran and (why := stale_reason(check, worktree))
    )
    return PhaseVerifyReport(results=results, uncounted=uncounted)


def review_phase_workflow(cwd: Path, phase_id: str) -> GateResult:
    return run_gate(cwd, phase_id)


def accept_phase(cwd: Path, phase_id: str) -> PhaseAcceptReport:
    snapshot = transition_phase(cwd, phase_id, "accept")
    if snapshot.status != GoalStatus.COMPLETE:
        return PhaseAcceptReport(snapshot=snapshot)
    offer = render_wants_offer(snapshot)
    skipped = state_checks_note(last_state_checks(cwd))
    try:
        digest = build_goal_memory_digest(snapshot.goal_id)
        interview = render_post_goal_interview(snapshot.goal_id) if mark_interview_prompted(snapshot.goal_id) else ""
        return PhaseAcceptReport(
            snapshot=snapshot,
            interview=interview,
            completion_note=COMPLETION_CRITIQUE_NUDGE,
            memory_digest=digest + offer,
            skipped_note=skipped,
        )
    except GoalsError as exc:
        return PhaseAcceptReport(
            snapshot=snapshot,
            warning=f"User memory warning: {exc}",
            completion_note=COMPLETION_CRITIQUE_NUDGE,
            memory_digest=offer,
            skipped_note=skipped,
        )
