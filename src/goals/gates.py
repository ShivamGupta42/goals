from __future__ import annotations

import os
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import NamedTuple

from goals.checkpoints import (
    COMPLETE_CHECKPOINT_STATUSES,
    checkpoint_is_asked,
    checkpoint_waits_on_user,
    is_user_checkpoint,
    phase_checkpoint_blockers,
    user_message_by_id,
)
from goals.criteria import criterion_cover_aliases, criterion_refs
from goals.empty_checks import empty_checks, is_empty_check, shown_command
from goals.models import (
    Evidence,
    GateFactType,
    GateFinding,
    GateResult,
    GateVerdict,
    GoalSnapshot,
    GoalStatus,
    Phase,
    PhaseStatus,
    PreconditionResult,
    Verification,
)
from goals.proof_inputs import reads_goal_state, stale_reason, text_sha256

#: Set in every step of `goals run`, and so in everything a step starts. Such a session is
#: bounded by the run's own caps (`--max-usd`, `--max-hours`).
IN_RUN_ENV = "GOALS_IN_RUN"

#: Env var for a run with nobody watching. Like ``GOALS_ENFORCE``, any non-empty
#: value turns it on. When on, only an engine-run, passing ``auto`` check covers
#: an acceptance criterion, a check whose command can never fail (``true``,
#: ``echo ok``; see ``goals.empty_checks``) does not count, and the first phase
#: needs the person's recorded yes.
UNATTENDED_ENV = "GOALS_UNATTENDED"


#: What bash gives a part of a pipe that SIGPIPE killed (128 + 13). A precondition that
#: exits with it fails: under pipefail the status is the rightmost part that did not exit
#: 0, so a failing part further left (`false | cat big.csv | head -1`) would hide behind it.
SIGPIPE_EXIT = 141


def unattended_run() -> bool:
    """Whether this run is unattended — the one place that reads the setting."""
    return bool(os.environ.get(UNATTENDED_ENV))


def goal_rules_apply(snapshot: GoalSnapshot, phase_id: str) -> bool:
    """Whether the goal-level rules (decision, budget, preconditions) hold for this phase.

    They hold from the second phase on: the first one is where the person says what they
    want. Reviews do not enforce phase order, so every later phase is held to them too.
    """
    return len(snapshot.phases) <= 1 or phase_id != snapshot.phases[0].phase_id


def goal_findings(
    snapshot: GoalSnapshot,
    phase_id: str,
    checked: Sequence[PreconditionResult],
    *,
    in_run: bool = False,
    finishing: str = "",
) -> list[GateFinding]:
    """What the goal itself still lacks before ``phase_id`` can pass or be accepted.

    ``checked`` holds the precondition results to judge: the ones just run for a review,
    or the ones recorded on the phase for an accept. ``in_run`` means a step of a live
    `goals run` (see ``goals.runtime.in_a_run``), whose caps stand in for the budget.
    ``finishing`` holds the commands that finish the goal, where it finishes: said for a
    precondition the unattended run refused.
    """
    if not goal_rules_apply(snapshot, phase_id):
        return []
    findings: list[GateFinding] = []
    if snapshot.budget_required and not snapshot.kind_recorded:
        findings.append(
            GateFinding(
                fact_type=GateFactType.NO_KIND,
                message=(
                    "This goal does not say what kind it is. Run `goals assess kind research` "
                    "if it asks for an answer, review or evaluation, or `goals assess kind "
                    "build` if it asks for a built thing."
                ),
            )
        )
    if snapshot.kind == "research" and not snapshot.decision_at_stake.strip():
        findings.append(
            GateFinding(
                fact_type=GateFactType.NO_DECISION,
                message=(
                    "This research goal names no decision that changes with the answer. Ask "
                    'the user which one, then run `goals assess decision "<the decision>"`.'
                ),
            )
        )
    if snapshot.budget is None and snapshot.budget_required and not in_run:
        findings.append(
            GateFinding(
                fact_type=GateFactType.NO_BUDGET,
                message=(
                    "This goal has no budget. Agree one with the user, then run `goals assess "
                    'budget --tokens N --hours H --finish "<condition that ends the goal>"`.'
                ),
            )
        )
    for precondition in snapshot.preconditions:
        # A result counts only for the command that is on record now.
        ran = (precondition.precondition_id, text_sha256(precondition.command))
        result = next(
            (r for r in checked if (r.precondition_id, r.command_sha256) == ran), None
        )
        if result is not None and result.passed:
            continue
        if result is None:
            why = f"has not passed in {phase_id}"
        elif result.exit_code == SIGPIPE_EXIT:
            why = (
                f"failed with exit code {SIGPIPE_EXIT}: a later step stopped reading early "
                "(SIGPIPE), so the pipe failed under pipefail; rewrite it so no step is cut "
                "short, for example `head -1 big.csv` instead of `cat big.csv | head -1`"
            )
        elif result.exit_code is not None:
            why = f"failed with exit code {result.exit_code}"
        elif _was_refused(result, precondition.command):
            step = "Finish the goal" if finishing else "Run this step"
            commands = finishing or f"`goals phase review {phase_id}`"
            why = (
                f"was not run, because an unattended run refuses it. {step} in a watched "
                f"session, where it may run: {commands}"
                if _refused_here(precondition.command)
                else "was not run, because an unattended run refused it; this session may run it"
            )
        else:
            why = "gave no exit code: it timed out or could not start"
        findings.append(
            GateFinding(
                fact_type=GateFactType.PRECONDITION_FAILED,
                message=(
                    f"cannot decide here: {_shown(precondition.question)} The precondition "
                    f"`{_shown(precondition.command)}` {why}."
                ),
                ref=precondition.precondition_id,
            )
        )
    return findings


def precondition_findings(snapshot: GoalSnapshot, accepting: str = "") -> list[GateFinding]:
    """The goal's preconditions that did not pass when last run for its last phase.

    Where a goal finishes, they are run again for that phase first (see
    ``goals.runtime.rerun_checks``), so a file deleted after the review is found.
    ``accepting`` names the phase whose accept would finish the goal, if not the last.
    """
    last = snapshot.phases[-1]
    phase_id = accepting or last.phase_id
    # The refused result is on record, so an accept alone is refused: a review runs it again.
    commands = f"`goals phase review {phase_id}`, then `goals phase accept {phase_id}`"
    if snapshot.status == GoalStatus.COMPLETE:
        commands = "`goals finish`"
    return [
        finding
        for finding in goal_findings(
            snapshot, last.phase_id, last.precondition_results, finishing=commands
        )
        if finding.fact_type == GateFactType.PRECONDITION_FAILED
    ]


def _refused_here(command: str) -> bool:
    """Whether this (unattended) run refuses the command."""
    from goals.runtime import check_refusal  # it imports this module

    return bool(check_refusal(command))


def _was_refused(result: PreconditionResult, command: str) -> bool:
    """Whether the result is an unattended run's refusal, which is then all its output."""
    from goals.runtime import screen_refusal  # it imports this module

    refusal = screen_refusal(command)
    return bool(refusal) and result.output_sha256 == text_sha256(refusal)


def goal_notes(snapshot: GoalSnapshot) -> list[str]:
    """Things a review says about the goal without blocking it."""
    notes: list[str] = []
    if snapshot.budget is None and not snapshot.budget_required:
        notes.append(
            "Warning: this goal has no budget. It was made without the need for one, so it "
            "is not blocked; set one with `goals assess budget`."
        )
    if snapshot.kind == "research":
        notes.extend(_tasks_without_adds(snapshot))
    return notes


def _tasks_without_adds(snapshot: GoalSnapshot, limit: int = 3) -> list[str]:
    """One note per part whose tasks do not say what they add to existing answers.

    Only the latest breakdown of each phase counts (recording one again replaces the
    earlier plan), and none from before a Discovery revision.
    """
    revisions = snapshot.discovery_revisions
    replaced = set(revisions[-1].earlier_breakdowns) if revisions else set()
    latest = {b.phase_id: b for b in snapshot.breakdowns if b.breakdown_id not in replaced}
    parts = [
        sub.statement
        for breakdown in latest.values()
        for sub in breakdown.subproblems
        if sub.tasks and not sub.adds.strip()
    ]
    notes = [
        f"Note: the tasks of part '{' '.join(part.split())}' do not say what they add to "
        'existing answers (`--adds "<what>"` on `goals assess breakdown`).'
        for part in parts[:limit]
    ]
    if len(parts) > limit:
        notes.append(f"Note: {len(parts) - limit} more part(s) do not say that either.")
    return notes


def _verify_step(phase: Phase, v: Verification) -> str:
    """How to get a new result for this check: verify, where this run may run it."""
    if not _refused_here(v.command):
        return f"Run `goals phase verify {phase.phase_id}`"
    return (
        "A verify here does not run it, because an unattended run refuses its command: "
        f"replace the check with one that may run here (record {phase.phase_id}'s evidence "
        f"again), or, in a watched session, run `goals phase verify {phase.phase_id}`"
    )


def stale_proof(phase: Phase, worktree: Path | None) -> list[GateFinding]:
    """One finding per check of this phase that passed once and no longer counts.

    Its inputs changed since it ran (told only with a ``worktree`` to hash them in), or it
    failed when it was run again before the goal finished.
    """
    if phase.evidence is None:
        return []
    findings: list[GateFinding] = []
    for v in phase.evidence.verifications:
        if v.rerun_failed:
            code = (
                f"exit code {v.exit_code}"
                if v.exit_code is not None
                else "it timed out or could not start"
            )
            message = (
                f"Check {v.verification_id} in {phase.phase_id} (covers {v.covers}) passed "
                f"when it was verified and failed when it was run again ({code}), so "
                f"{phase.phase_id}'s proof is stale and {phase.phase_id} does not count as "
                f"accepted. Fix the cause. {_verify_step(phase, v)}, then "
                f"`goals phase review {phase.phase_id}` and `goals phase accept "
                f"{phase.phase_id}`. If the check could only hold part-way through the goal, "
                "record that phase's evidence again with one that still holds."
            )
        elif worktree is not None and (reason := stale_reason(v, worktree)):
            message = (
                f"Check {v.verification_id} (covers {v.covers}) is stale: {reason}. "
                f"{_verify_step(phase, v)} again."
            )
        else:
            continue
        findings.append(
            GateFinding(
                fact_type=GateFactType.STALE_PROOF, message=message, ref=v.verification_id
            )
        )
    return findings


#: The user checkpoint whose "yes" lets a goal finish with checks that were not run again.
NOT_RECHECKED_CHECKPOINT = "not-rechecked"
#: The user checkpoint whose "yes" lets a research goal be called a build goal.
CHANGE_KIND_CHECKPOINT = "change-kind"
#: Checkpoints that lift a rule: in full only on a reply the host's hook recorded.
GATE_APPROVALS = frozenset({NOT_RECHECKED_CHECKPOINT, CHANGE_KIND_CHECKPOINT})
#: How such an approval closed at a terminal is named, wherever it is shown.
TERMINAL_CONFIRMATION = (
    "not verified (terminal confirmation, an accident guard, not proof of a person)"
)
#: Said where Goals asks the agent to get one.
APPROVAL_ROUTE = (
    "It counts in full only on their reply as the Goals hook records it. On a goal no agent "
    "session has touched, a yes typed at an interactive terminal (`--unverified`) is also "
    f"taken, and recorded as {TERMINAL_CONFIRMATION}."
)


class SkippedCheck(NamedTuple):
    """A recorded check a rerun did not run, and the exact proof it belongs to."""

    phase_id: str
    verification_id: str
    proof_revision: str
    command_sha256: str


def check_names(checks: Sequence[tuple[str, ...]], limit: int = 12) -> str:
    """``P2/V-1, P3/V-2`` for checks that start ``(phase id, verification id)``."""
    more = f" (+{len(checks) - limit} more)" if len(checks) > limit else ""
    return ", ".join(f"{check[0]}/{check[1]}" for check in checks[:limit]) + more


def _shown(value: str) -> str:
    """A recorded value as one line of the prompt a person answers. What can't be printed is
    shown as its escape (``\\x1b``, ``\\r``), not sent to the terminal, where it could repaint
    what they are approving."""
    visible = "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in value
    )
    return " ".join(visible.split())


def _last_run(v: Verification) -> str:
    if v.ran:
        return "failed the last time it ran"
    return "was not run by the last verify" if v.ran_at else "was never run"


def unproven_acceptance(phase: Phase) -> list[GateFinding]:
    """Why an accepted phase's proof is not whole: a check that did not pass, or no review.

    Running checks again after the accept drops the review and can leave a failed check on
    a phase that still says accepted. A rerun's own failures are told by ``stale_proof``.
    """
    checks = phase.evidence.verifications if phase.evidence is not None else []
    findings = [
        GateFinding(
            fact_type=GateFactType.STALE_PROOF,
            message=(
                f"{phase.phase_id}'s proof is not whole: its check {v.verification_id} (covers "
                f"{v.covers}) {_last_run(v)}. "
                f"{_verify_step(phase, v)}, then `goals phase review {phase.phase_id}`."
            ),
            ref=v.verification_id,
        )
        for v in checks
        if v.kind == "auto"
        and v.command.strip()
        and not v.rerun_failed
        and not (v.ran and v.passed)
    ]
    if findings or any(v.rerun_failed for v in checks):
        return findings
    if phase.reviews and phase.reviews[-1].verdict == GateVerdict.PASS:
        return []
    return [
        GateFinding(
            fact_type=GateFactType.STALE_PROOF,
            message=(
                f"{phase.phase_id} has no passing review of the proof it holds now. Run "
                f"`goals phase review {phase.phase_id}`."
            ),
            ref=phase.phase_id,
        )
    ]


def unproven_assumptions(snapshot: GoalSnapshot, phase: Phase) -> list[GateFinding]:
    """What the phase's own review would say now of its load-bearing assumptions: one can be
    bound to a phase after it was accepted."""
    load_bearing, _ = proof_targets(snapshot, phase.phase_id)
    phase_id = phase.phase_id
    return [
        finding.model_copy(
            update={
                "message": (
                    f"{phase_id} is accepted, but its review would not pass now: "
                    f"{finding.message} To add the check, record all of {phase_id}'s evidence "
                    f"again with it (`goals phase evidence {phase_id} --file <evidence.json>`), "
                    f"run `goals phase verify {phase_id}`, `goals phase review {phase_id}` and "
                    f"`goals phase accept {phase_id}`, then run this command again."
                )
            }
        )
        for finding in _evidence_findings(
            phase, phase.evidence or Evidence(), load_bearing, unattended=unattended_run()
        )
        if finding.fact_type == GateFactType.MISSING_FALSIFIER
    ]


def _open_checkpoints(phase: Phase) -> list[GateFinding]:
    """The checkpoints that would block the phase's own review now: one can be opened on a
    phase after it was accepted."""
    findings = []
    for checkpoint in phase.checkpoints:
        alone = phase.model_copy(update={"checkpoints": [checkpoint]})
        target = f"{phase.phase_id} {checkpoint.checkpoint_id}"
        record = f"goals checkpoint record {target}"
        when = "When it is met"
        if is_user_checkpoint(checkpoint):
            when = "On the user's yes"
            if not checkpoint_is_asked(checkpoint):
                when = f"Run `{record} --status needs_user`, ask the user and end your turn; on their yes"
        findings += [
            GateFinding(
                fact_type=GateFactType.OPEN_CHECKPOINT,
                message=(
                    f"{phase.phase_id} is accepted, but its review would not pass now: {issue} "
                    f"{when} run `{record} --status passed`, or drop it with `goals checkpoint "
                    f'waive {target} --reason "<why>"`, then run this command again.'
                ),
                ref=f"{phase.phase_id}/{checkpoint.checkpoint_id}",
                waits_on_user=checkpoint_waits_on_user(checkpoint),
            )
            for issue in phase_checkpoint_blockers(alone)
        ]
    return findings


def not_rechecked_phase_id(snapshot: GoalSnapshot) -> str:
    """The phase the ``not-rechecked`` question is recorded on: the last one."""
    return snapshot.phases[-1].phase_id


def rerun_findings(
    snapshot: GoalSnapshot,
    not_rechecked: Sequence[SkippedCheck],
    accepted: Collection[SkippedCheck],
    *,
    reviewing: str = "",
    finishing: str = "",
    refused: Collection[SkippedCheck] = (),
    worktree: Path | None = None,
) -> list[GateFinding]:
    """What stands against finishing the goal once its recorded checks have been run again.

    ``reviewing`` names the phase the review judges itself, and ``finishing`` the one about
    to be accepted. ``accepted`` holds the checks the rerun left out that the user agreed to
    finish without; ``refused`` those of ``not_rechecked`` left out because an unattended
    run refuses their commands (the rest met the time cap). With a ``worktree``, a check
    of another phase whose declared input changed stands against finishing too, and so does
    a load-bearing assumption of an accepted phase that no check of it proves, and a
    required checkpoint of one that is open. Checks that only ask Goals about the goal are
    listed elsewhere and stand against nothing (see ``goals.proof_inputs.reads_goal_state``).
    """
    others = [phase for phase in snapshot.phases if phase.phase_id != reviewing]
    findings = [finding for phase in others for finding in stale_proof(phase, worktree)]
    findings += [
        finding
        for phase in others
        if phase.status == PhaseStatus.ACCEPTED or phase.phase_id == finishing
        for finding in unproven_acceptance(phase)
    ]
    findings += [
        finding
        for phase in others
        if phase.status == PhaseStatus.ACCEPTED and phase.phase_id != finishing
        for finding in [*unproven_assumptions(snapshot, phase), *_open_checkpoints(phase)]
    ]
    cut = [check for check in not_rechecked if check not in accepted]
    if not cut:
        return findings
    asked_on = not_rechecked_phase_id(snapshot)
    record = f"goals checkpoint record {asked_on} {NOT_RECHECKED_CHECKPOINT}"
    capped = [check for check in cut if check not in refused]
    refusals = [check for check in cut if check in refused]
    reasons = []
    if capped:
        reasons.append(f"because the time cap of one rerun was reached: {check_names(capped)}")
    if refusals:
        reasons.append(
            f"because an unattended run refuses their commands: {check_names(refusals)}"
        )
    other_ways = []
    if capped:
        other_ways.append("Or give the rerun more time with GOALS_RERUN_CAP_SECONDS.")
    if refusals:
        other_ways.append("Or finish the goal in a watched session, where they may run.")
    findings.append(
        GateFinding(
            fact_type=GateFactType.NOT_RECHECKED,
            message=(
                f"{len(cut)} recorded check(s) were not rechecked, {'; and '.join(reasons)}. "
                "The goal can't finish on them unless the user accepts that. Ask them: run "
                f"`{record} --kind approval --status needs_user`, name these checks to them "
                f"and end your turn; on their yes run `{record} --status passed`. "
                f"{APPROVAL_ROUTE} {' '.join(other_ways)}"
            ),
            ref=NOT_RECHECKED_CHECKPOINT,
            waits_on_user=not refusals,  # a refused check can be replaced
        )
    )
    return findings


def proof_targets(
    snapshot: GoalSnapshot, phase_id: str
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The ``(id, statement)`` pairs a phase must prove with executed checks.

    Returns (load-bearing assumptions, auto-proof desired properties) bound to the
    phase. Both need an engine-run ``auto`` verification whose ``covers`` is the id.
    """
    load_bearing = [
        (assumption.assumption_id, assumption.statement)
        for assumption in snapshot.assumptions
        if assumption.depends_on and assumption.phase_id == phase_id
    ]
    desired = [
        (wanted.property_id, wanted.statement)
        for wanted in snapshot.desired_properties
        if wanted.proof == "auto" and wanted.status == "active" and wanted.phase_id == phase_id
    ]
    return load_bearing, desired


def revision_blocks(snapshot: GoalSnapshot, phase_id: str) -> str | None:
    """Why a phase can't be reviewed or accepted yet after a Discovery revision.

    Until the user re-confirms the first phase, later phases would only be
    re-approved against the old framing on their old evidence.
    """
    if not snapshot.discovery_revisions or snapshot.discovery_revisions[-1].settled:
        return None
    if not snapshot.phases or phase_id == snapshot.phases[0].phase_id:
        return None
    first = snapshot.phases[0].phase_id
    return (
        f"Discovery was revised, so {phase_id} waits until {first} is re-confirmed "
        f"with the user and accepted. Record what they want now (`goals assess pain`/`want`), "
        f"re-confirm {first}, then review {phase_id} against the new framing."
    )


def unattended_confirmation_blocks(snapshot: GoalSnapshot, phase_id: str) -> str | None:
    """Why an unattended run can't accept the first phase yet, or None.

    The first phase is where the person says "yes, this is what I want". It needs
    a user checkpoint closed on a reply the Goals hook recorded; one closed with
    ``--unverified`` or by the agent alone does not count. "First" is the first
    phase of whatever design is active: a custom loop design replaces the default
    phases, so this keys on ``snapshot.phases[0]``, never on the id ``P1``.
    """
    if not snapshot.phases or phase_id != snapshot.phases[0].phase_id:
        return None
    if any(
        is_user_checkpoint(checkpoint)
        and checkpoint.status in COMPLETE_CHECKPOINT_STATUSES
        and not checkpoint.unverified
        and checkpoint.user_message_id
        and user_message_by_id(snapshot, checkpoint.user_message_id) is not None
        for checkpoint in snapshot.phases[0].checkpoints
    ):
        return None
    return (
        f"{UNATTENDED_ENV} is set, so {phase_id} can't be accepted without the person's yes "
        "on record. Ask them with a user checkpoint (`goals checkpoint record "
        f"{phase_id} alignment --kind understanding --status needs_user`), wait for their "
        "reply, and close it on that recorded reply. A checkpoint closed with --unverified "
        "does not count."
    )


def review_phase(
    phase: Phase,
    *,
    load_bearing: Sequence[tuple[str, str]] = (),
    desired: Sequence[tuple[str, str]] = (),
    attempt: int = 1,
    max_attempts: int = 3,
    unattended: bool = False,
    worktree: Path | None = None,
    goal: Sequence[GateFinding] = (),
    notes: Sequence[str] = (),
) -> GateResult:
    """Gate a phase on *executed* proof, not narrated proof.

    ``load_bearing`` and ``desired`` are the phase's load-bearing assumptions and
    auto-proof desired properties as ``(id, statement)`` pairs (from
    ``proof_targets``). A phase passes only when its acceptance criteria and each
    of those are backed by a verification the engine actually ran and that
    passed — see ``_evidence_findings``. With ``unattended`` (see
    ``unattended_run``), a manual, production or waived check no longer covers a
    criterion, and neither does an ``auto`` check whose command always succeeds;
    only an engine-run, passing ``auto`` check that can fail does.

    ``worktree`` lets the gate re-hash each check's inputs; a stale check does not count.
    ``goal`` holds what the goal itself lacks (see ``goal_findings``) and ``notes`` what is
    said without blocking.
    """
    capped_attempt = max(1, min(attempt, max_attempts))
    checkpoint_issues = phase_checkpoint_blockers(phase)
    if checkpoint_issues:
        needs_user = any(checkpoint_waits_on_user(checkpoint) for checkpoint in phase.checkpoints)
        return GateResult(
            gate_id="phase-review",
            verdict=GateVerdict.NEEDS_HUMAN
            if needs_user
            else _blocked_after_cap(capped_attempt, max_attempts),
            summary=_summary(
                "A required checkpoint is not complete.", capped_attempt, max_attempts
            ),
            # What the goal lacks is said now too, not only once the user has answered.
            p0=[*checkpoint_issues, *(finding.message for finding in goal)],
            p2=list(notes),
            attempts=capped_attempt,
        )
    evidence = phase.evidence
    if evidence is None:
        summary = "No evidence was recorded for this phase."
        unproven = [
            GateFinding(
                fact_type=GateFactType.NO_EVIDENCE,
                message="Record phase evidence before review.",
            )
        ]
    else:
        summary = "Evidence is not verified by execution."
        unproven = _evidence_findings(
            phase,
            evidence,
            load_bearing,
            desired,
            unattended=unattended,
            worktree=worktree,
        )
    findings = [*goal, *unproven]
    if findings:
        if not unproven:
            summary = "The goal is not ready for this phase."
        verdict = _blocked_after_cap(capped_attempt, max_attempts)
        summary = _summary(summary, capped_attempt, max_attempts)
        if all(finding.waits_on_user for finding in findings):  # not a failed attempt
            verdict = GateVerdict.NEEDS_HUMAN
            summary = "Only the user can settle what is left. Ask them if you have not yet."
        return GateResult(
            gate_id="phase-review",
            verdict=verdict,
            summary=summary,
            p0=[finding.message for finding in findings],
            p2=list(notes),
            findings=findings,
            attempts=capped_attempt,
        )
    return GateResult(
        gate_id="phase-review",
        verdict=GateVerdict.PASS,
        summary=_proof_words(phase, evidence, unattended),
        p2=list(notes),
        attempts=capped_attempt,
    )


def _proof_words(phase: Phase, evidence: Evidence, unattended: bool) -> str:
    """How the evidence of a passing review was proven: outside an unattended run a criterion
    can also rest on a reason someone wrote (a manual, production or waived check)."""
    refs = criterion_refs(phase)
    counted = [v for v in evidence.verifications if _verification_counts_as_coverage(v, unattended)]
    executed = {v.covers.strip() for v in counted if v.kind == "auto"}
    written = [
        ref.criterion_id for ref in refs if executed.isdisjoint(criterion_cover_aliases(phase, ref))
    ]
    if not refs and not executed:
        return "No executed check counts: the evidence rests on a written reason."
    if not written:
        return "Evidence is verified by executed checks."
    names = ", ".join(written)
    if len(written) == len(refs):
        return f"No criterion has an executed check: each rests on a written reason ({names})."
    return (
        "Evidence is verified by executed checks, except for criteria that rest on a written "
        f"reason only ({names})."
    )


def _evidence_findings(
    phase: Phase,
    evidence: Evidence,
    load_bearing: Sequence[tuple[str, str]],
    desired: Sequence[tuple[str, str]] = (),
    *,
    unattended: bool = False,
    worktree: Path | None = None,
) -> list[GateFinding]:
    """Block unless the claims are backed by checks the engine ran and passed.

    Returns typed *facts* about the proof state — never human categories; the rubric
    (``goals.rubric``) maps facts to a vocabulary at read-time. Each fact's ``message``
    is verbatim, so ``GateResult.p0`` (derived from these) stays back-compatible.

    Two un-gameable requirements (the engine never decides *what* to test — the
    model does — it only insists the proof was executed, not narrated):
      1. every acceptance criterion is covered by a valid verification, and
      2. every load-bearing assumption has an ``auto`` falsifier that ran and passed
         — a test that would fail if the assumption were false.
    """
    findings: list[GateFinding] = []
    if evidence.acceptance_not_met:
        findings.append(
            GateFinding(
                fact_type=GateFactType.ACCEPTANCE_NOT_MET,
                message="Some acceptance criteria are explicitly not met.",
            )
        )
    if evidence.ambiguous:
        findings.append(
            GateFinding(
                fact_type=GateFactType.AMBIGUOUS,
                message="Some acceptance criteria are ambiguous.",
            )
        )

    stale = stale_proof(phase, worktree)
    findings.extend(stale)
    outdated = {finding.ref for finding in stale}  # each input is hashed once per review
    verifications = [v for v in evidence.verifications if v.verification_id not in outdated]
    for v in verifications:
        if v.kind == "auto" and not v.command.strip():
            findings.append(
                GateFinding(
                    fact_type=GateFactType.VERIFICATION_UNRUNNABLE,
                    message=f"Auto verification {v.verification_id} has no command to run.",
                    ref=v.verification_id,
                )
            )
        if v.kind in {"manual", "production", "waived"} and not v.rationale.strip():
            findings.append(
                GateFinding(
                    fact_type=GateFactType.VERIFICATION_UNRUNNABLE,
                    message=(
                        f"{v.kind.title()} verification {v.verification_id} needs a rationale "
                        "(why local automated proof is not appropriate)."
                    ),
                    ref=v.verification_id,
                )
            )

    failed = [v for v in verifications if v.kind == "auto" and v.ran and not v.passed]
    for v in failed:
        findings.append(
            GateFinding(
                fact_type=GateFactType.CHECK_FAILED,
                message=f"Automated check {v.verification_id} ran and failed (covers {v.covers}).",
                ref=v.verification_id,
            )
        )

    if not any(_verification_counts_as_coverage(v, unattended) for v in verifications):
        # A check that ran and failed already carries the signal via CHECK_FAILED;
        # suppress the generic line so the CLI and the memory friction note do not
        # double-report. The no-check-ran case still emits it (preserving the gate's
        # prose-rejection guarantee).
        if not failed and not stale:
            findings.append(
                GateFinding(
                    fact_type=GateFactType.NO_PASSING_CHECK,
                    message=(
                        "No automated check has been executed and passed. Add a runnable check "
                        "and run `goals phase verify` (recorded notes are not proof)."
                        + (empty_check_note(verifications) if unattended else "")
                        + state_check_note(verifications)
                    ),
                )
            )

    findings.extend(_criterion_coverage_findings(verifications, phase, unattended=unattended))

    for assumption_id, statement in load_bearing:
        if not any(auto_check_proves(v, assumption_id, unattended) for v in verifications):
            findings.append(
                GateFinding(
                    fact_type=GateFactType.MISSING_FALSIFIER,
                    message=(
                        f"Load-bearing assumption needs an auto falsifier that ran and passed "
                        f"({assumption_id}): {statement}. Add a verification whose `covers` is "
                        f"this id with kind=auto and let `goals phase verify` run it — a manual "
                        f"or waived check does not count for a load-bearing assumption. If it "
                        f"isn't load-bearing, drop --depends; if it can only be tested in a later "
                        f"phase, move it there with --phase."
                        + (empty_check_note(verifications, {assumption_id}) if unattended else "")
                        + state_check_note(verifications, {assumption_id})
                    ),
                    ref=assumption_id,
                )
            )

    for property_id, statement in desired:
        if not any(auto_check_proves(v, property_id, unattended) for v in verifications):
            findings.append(
                GateFinding(
                    fact_type=GateFactType.MISSING_FALSIFIER,
                    message=(
                        f"Desired property needs an automated check that ran and passed "
                        f"({property_id}): {statement}. Add a verification whose `covers` is "
                        f"this id with kind=auto and let `goals phase verify` run it — the user "
                        f"asked for this outcome, so a manual or waived check does not count."
                        + (empty_check_note(verifications, {property_id}) if unattended else "")
                        + state_check_note(verifications, {property_id})
                    ),
                    ref=property_id,
                )
            )

    return findings


def _criterion_coverage_findings(
    verifications: Sequence[Verification], phase: Phase, *, unattended: bool = False
) -> list[GateFinding]:
    findings: list[GateFinding] = []
    for ref in criterion_refs(phase):
        aliases = criterion_cover_aliases(phase, ref)
        if any(
            _verification_counts_as_coverage(v, unattended) and v.covers.strip() in aliases
            for v in verifications
        ):
            continue
        if unattended:
            message = (
                f"Acceptance criterion {ref.criterion_id} has no automated check that ran and "
                f"passed: {ref.text}. {UNATTENDED_ENV} is set, so a manual, production or "
                f"waived check does not count."
                f"{empty_check_note(verifications, aliases)} Add an auto check whose `covers` is "
                f"{ref.criterion_id} and run `goals phase verify {phase.phase_id}`. If it can't "
                f"be checked automatically, ask the person with a user checkpoint "
                f"(`goals checkpoint record {phase.phase_id} <id> --status needs_user`) and "
                f"wait for their answer."
            )
        else:
            message = (
                f"Acceptance criterion {ref.criterion_id} has no valid verification: "
                f"{ref.text}"
            )
        message += state_check_note(verifications, aliases)
        findings.append(
            GateFinding(
                fact_type=GateFactType.CRITERION_UNVERIFIED,
                message=message,
                ref=ref.criterion_id,
            )
        )
    return findings


def empty_check_note(
    verifications: Sequence[Verification], covers: Collection[str] | None = None
) -> str:
    """A sentence naming each ``auto`` check that can never fail, for an unattended run.

    With ``covers`` it names only the checks covering one of those ids (one criterion);
    without, every such check. Empty when there is none, so the message is unchanged.
    """
    named = [
        f"check {v.verification_id} (`{shown_command(v.command)}`)"
        for v in empty_checks(verifications)
        if covers is None or v.covers.strip() in covers
    ]
    if not named:
        return ""
    return (
        f" {UNATTENDED_ENV} is set, so {', '.join(named)} does not count either: its command "
        "always succeeds, so it proves nothing."
    )


def state_check_note(
    verifications: Sequence[Verification], covers: Collection[str] | None = None
) -> str:
    """A sentence naming each passing check that only asks Goals about the goal.

    With ``covers`` it names only the checks covering one of those ids. Empty when there is
    none, so the message is unchanged.
    """
    named = [
        f"check {v.verification_id} (`{shown_command(v.command)}`)"
        for v in verifications
        if v.kind == "auto"
        and v.passed
        and reads_goal_state(v.command)
        and (covers is None or v.covers.strip() in covers)
    ]
    if not named:
        return ""
    return (
        f" Passing {', '.join(named)} does not count: it only asks Goals about the goal, "
        "which proves nothing about the work. Add a check of the work."
    )


def auto_check_proves(v: Verification, target_id: str, unattended: bool = False) -> bool:
    """Whether ``v`` is an engine-run, passing ``auto`` check for ``target_id``.

    The test for a load-bearing assumption or a ``--proof auto`` property. Unattended, a check
    whose command always succeeds does not count (see ``goals.empty_checks``).
    """
    return (
        v.covers.strip() == target_id
        and v.kind == "auto"
        and _verification_counts_as_coverage(v, unattended)
    )


def _verification_counts_as_coverage(v: Verification, unattended: bool = False) -> bool:
    if v.kind == "auto":
        if reads_goal_state(v.command):
            return False  # it is not rerun at the end, and says nothing about the work
        if unattended and is_empty_check(v.command):
            return False
        return v.ran and v.passed
    if unattended:
        return False
    return bool(v.rationale.strip())


def _blocked_after_cap(attempt: int, max_attempts: int) -> GateVerdict:
    return GateVerdict.BLOCKED if attempt >= max_attempts else GateVerdict.FAIL


def _summary(base: str, attempt: int, max_attempts: int) -> str:
    if attempt >= max_attempts:
        return f"{base} Review-fix cap reached; ask for help or change approach."
    return base
