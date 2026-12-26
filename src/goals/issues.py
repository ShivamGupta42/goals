from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from goals.architecture import analyze_code_architecture
from goals.capabilities import analyze_capabilities
from goals.checkpoints import checkpoint_is_asked, checkpoint_waits_on_user, is_future_phase
from goals.decisions import should_surface_decision
from goals.empty_checks import empty_checks, shown_command
from goals.gates import (
    auto_check_proves,
    goal_findings,
    not_rechecked_phase_id,
    proof_targets,
    review_phase,
    revision_blocks,
    stale_proof,
    unattended_run,
    unproven_assumptions,
)
from goals.merge_readiness import analyze_merge_readiness
from goals.models import (
    ArchitectureCheckReport,
    CapabilityCheckReport,
    CheckpointStatus,
    GateFactType,
    GateFindingCategory,
    GateResult,
    GateVerdict,
    GoalIssue,
    GoalIssueReport,
    GoalSnapshot,
    GoalStatus,
    MergeReadinessReport,
    Phase,
    PhaseStatus,
    SourceFreshnessReport,
)
from goals.rubric import representative_category
from goals.runtime import in_a_run
from goals.sources import analyze_source_freshness, unresolved_claims

# Category-aware next step for a failing gate issue. The text renders in `goals check`
# (workflows._issue_lines appends `Next: {suggested_action}`), so it carries the rubric
# into plain output without touching the gate kernel.
_GATE_CATEGORY_ACTION: dict[GateFindingCategory, str] = {
    GateFindingCategory.BUG: "A check the agent ran is failing — fix the code, then re-verify.",
    GateFindingCategory.GAP: "Finish the unmet acceptance criterion, then re-verify.",
    GateFindingCategory.VERIFICATION_MISS: (
        "Add and run a check that proves this, then re-review."
    ),
}


@dataclass(frozen=True)
class AnalyzerResults:
    capability: CapabilityCheckReport | None = None
    architecture: ArchitectureCheckReport | None = None
    merge: MergeReadinessReport | None = None
    source_freshness: SourceFreshnessReport | None = None


def analyze_goal_issues(
    snapshot: GoalSnapshot,
    *,
    analyzer_results: AnalyzerResults | None = None,
) -> GoalIssueReport:
    analyzer_results = analyzer_results or AnalyzerResults()
    issues: list[GoalIssue] = []
    issues.extend(_state_issues(snapshot))
    issues.extend(_phase_issues(snapshot))
    issues.extend(_goal_rule_issues(snapshot))
    issues.extend(_decision_issues(snapshot))
    issues.extend(_source_issues(snapshot, analyzer_results.source_freshness))
    issues.extend(_capability_issues(snapshot, analyzer_results.capability))
    issues.extend(_risk_issues(snapshot))
    issues.extend(_architecture_issues(snapshot, analyzer_results.architecture))
    issues.extend(_merge_readiness_issues(snapshot, analyzer_results.merge))
    user_questions = [issue.summary for issue in issues if issue.needs_user]
    agent_actions = _unique(
        [
            issue.suggested_action
            for issue in issues
            if issue.suggested_action and not issue.needs_user
        ]
    )
    blocking = [issue for issue in issues if issue.severity == "p0"]
    return GoalIssueReport(
        goal_id=snapshot.goal_id,
        passed=not blocking,
        summary=(
            f"Found {len(issues)} issue(s): "
            f"{len(blocking)} blocking, "
            f"{len([issue for issue in issues if issue.severity == 'p1'])} important, "
            f"{len([issue for issue in issues if issue.severity == 'p2'])} advisory."
        ),
        issues=issues,
        user_questions=user_questions,
        agent_actions=agent_actions,
    )


def render_issue_report(report: GoalIssueReport) -> str:
    lines = [
        "# Goal Issue Report",
        "",
        f"Goal: {report.goal_id}",
        f"Overall: {'pass' if report.passed else 'needs attention'}",
        "",
        report.summary,
        "",
        "## Needs The User",
        _bullets(report.user_questions or ["No important user decision is waiting."]),
        "",
        "## Agent Can Work On",
        _bullets(report.agent_actions or ["No agent-side actions are currently suggested."]),
        "",
        "## Issues",
    ]
    if not report.issues:
        lines.append("- No issues found.")
    for issue in report.issues:
        user = " user" if issue.needs_user else ""
        lines.append(f"- [{issue.severity.upper()}][{issue.area}{user}] {issue.summary}")
        if issue.detail:
            lines.append(f"  Detail: {issue.detail}")
        if issue.suggested_action:
            lines.append(f"  Next: {issue.suggested_action}")
    return "\n".join(lines) + "\n"


def _state_issues(snapshot: GoalSnapshot) -> list[GoalIssue]:
    issues: list[GoalIssue] = []
    accepted = [phase for phase in snapshot.phases if phase.status == PhaseStatus.ACCEPTED]
    if snapshot.status == GoalStatus.COMPLETE and len(accepted) != len(snapshot.phases):
        issues.append(
            GoalIssue(
                severity="p0",
                area="state",
                summary="Goal is marked complete before every phase is accepted.",
                suggested_action="Run `goals repair`, inspect events, and accept only reviewed phases.",
            )
        )
    if snapshot.status == GoalStatus.ACTIVE and snapshot.current_phase is None:
        issues.append(
            GoalIssue(
                severity="p0",
                area="state",
                summary="Goal is active but has no current phase.",
                suggested_action="Run `goals repair` or inspect the event log before continuing.",
            )
        )
    if not snapshot.definition_of_done:
        issues.append(
            GoalIssue(
                severity="p2",
                area="state",
                summary="Definition of done is missing.",
                suggested_action="Record a plain-language definition of done before closing the goal.",
            )
        )
    for blocker in snapshot.blockers:
        issues.append(
            GoalIssue(
                severity="p0",
                area="state",
                summary=f"Blocker recorded: {blocker}",
                suggested_action="Resolve the blocker or record why the goal can continue safely.",
            )
        )
    return issues


def _stale_proof_issues(snapshot: GoalSnapshot, phase: Phase, refs: list[str]) -> list[GoalIssue]:
    """A proof can stop counting after a phase passed, or was accepted: say so, once."""
    stale = stale_proof(phase, Path(snapshot.topology.worktree_path))
    if not stale:
        return []
    checks = phase.evidence.verifications if phase.evidence is not None else []
    why = (
        "a check failed when it was run again"
        if any(v.rerun_failed for v in checks)
        else "a file a check read has changed"
    )
    return [
        GoalIssue(
            severity="p1",
            area="evidence",
            summary=f"{phase.phase_id}'s proof is stale: {why}.",
            detail=" ".join(finding.message for finding in stale),
            suggested_action=(
                f"Run `goals phase verify {phase.phase_id}`, then "
                f"`goals phase review {phase.phase_id}`."
            ),
            evidence_refs=refs,
        )
    ]


def _goal_rule_issues(snapshot: GoalSnapshot) -> list[GoalIssue]:
    """What the gate would say the goal itself lacks, for the phase being worked on.

    Nothing is run here: a precondition is judged on its latest recorded result, from this
    phase or an earlier one.
    """
    ids = [phase.phase_id for phase in snapshot.phases]
    if snapshot.current_phase not in ids:
        return []
    reached = snapshot.phases[: ids.index(snapshot.current_phase) + 1]
    checked = next(
        (p.precondition_results for p in reversed(reached) if p.precondition_results), []
    )
    phase_id = snapshot.current_phase
    return [
        GoalIssue(
            severity="p1",
            area="gate",
            summary=finding.message,
            suggested_action=f"Settle this, then run `goals phase review {phase_id}`.",
            evidence_refs=[f"phase:{phase_id}"],
        )
        for finding in goal_findings(snapshot, phase_id, checked, in_run=in_a_run(snapshot))
    ]


def _phase_issues(snapshot: GoalSnapshot) -> list[GoalIssue]:
    issues: list[GoalIssue] = []
    current_phase = snapshot.current_phase
    issues.extend(_revision_issues(snapshot))
    for phase in snapshot.phases:
        refs = [f"phase:{phase.phase_id}"]
        checkpoints = phase.checkpoints
        if is_future_phase(snapshot, phase.phase_id):
            # Not reached yet: its pending checks aren't actionable now (listing them
            # as "complete or waive" only invites closing them early). Anything
            # already put to the user still shows.
            checkpoints = [c for c in checkpoints if checkpoint_is_asked(c)]
        issues.extend(_checkpoint_issues(phase.phase_id, checkpoints, refs))
        issues.extend(_stale_proof_issues(snapshot, phase, refs))
        if phase.status == PhaseStatus.ACCEPTED:
            issues.extend(_unproven_property_issues(snapshot, phase, refs))
            issues.extend(_unproven_assumption_issues(snapshot, phase, refs))
            if not phase.reviews or phase.reviews[-1].verdict != GateVerdict.PASS:
                issues.append(
                    GoalIssue(
                        severity="p0",
                        area="gate",
                        summary=f"{phase.phase_id} is accepted without a passing latest review.",
                        suggested_action=f"Run `goals phase review {phase.phase_id}` before accepting this phase.",
                        evidence_refs=refs,
                    )
                )
            continue
        if phase.phase_id == current_phase and phase.evidence is None:
            issues.append(
                GoalIssue(
                    severity="p1",
                    area="evidence",
                    summary=f"{phase.phase_id} has no evidence yet.",
                    suggested_action=f"Create evidence and run `goals phase evidence {phase.phase_id} --file ...`.",
                    evidence_refs=refs,
                )
            )
        if phase.evidence is not None:
            issues.extend(_evidence_issues(phase.phase_id, phase.evidence, refs))
            load_bearing, desired = proof_targets(snapshot, phase.phase_id)
            synthetic_review = review_phase(
                phase, load_bearing=load_bearing, desired=desired, unattended=unattended_run()
            )
            if synthetic_review.verdict != GateVerdict.PASS and not phase.reviews:
                issues.append(
                    GoalIssue(
                        severity="p1",
                        area="gate",
                        summary=f"{phase.phase_id} is not ready for review.",
                        detail=synthetic_review.summary,
                        suggested_action=f"Fix evidence gaps before running `goals phase review {phase.phase_id}`.",
                        evidence_refs=refs,
                    )
                )
        if phase.status == PhaseStatus.NEEDS_REVIEW and not phase.reviews and not revision_blocks(
            snapshot, phase.phase_id
        ):
            # (While a revision is open, the revision issue says what to do first.)
            issues.append(
                GoalIssue(
                    severity="p1",
                    area="gate",
                    summary=f"{phase.phase_id} has evidence but no review.",
                    suggested_action=f"Run `goals phase review {phase.phase_id}`.",
                    evidence_refs=refs,
                )
            )
        if phase.reviews:
            latest = phase.reviews[-1]
            category = representative_category(latest.all_findings)
            unasked = _unasked_not_rechecked(snapshot, latest)
            if unasked:
                issues.append(
                    GoalIssue(
                        severity="p1",
                        area="gate",
                        summary=f"{phase.phase_id} latest review needs a yes nobody asked for.",
                        suggested_action=unasked,
                        evidence_refs=refs,
                        category=category,
                    )
                )
            elif latest.verdict == GateVerdict.NEEDS_HUMAN and not _still_waits(
                snapshot, phase, latest
            ):
                # The gate only says needs_human while a checkpoint waits on the
                # user. Once they've answered, that verdict is stale: don't keep
                # reporting "waiting on you" (the agent would re-ask them).
                issues.append(
                    GoalIssue(
                        severity="p1",
                        area="gate",
                        summary=(
                            f"{phase.phase_id} latest review was waiting on a checkpoint "
                            "that no longer needs the user."
                        ),
                        suggested_action=(
                            f"Run `goals phase review {phase.phase_id}` again once its "
                            "evidence is ready."
                        ),
                        evidence_refs=refs,
                        category=category,
                    )
                )
            elif latest.verdict in {GateVerdict.BLOCKED, GateVerdict.NEEDS_HUMAN, GateVerdict.UNSAFE}:
                # Escalation case (cap reached or human gate): keep the "ask for help"
                # action, but still carry the rubric tag.
                issues.append(
                    GoalIssue(
                        severity="p0",
                        area="gate",
                        summary=f"{phase.phase_id} latest review is {latest.verdict}.",
                        detail=latest.summary,
                        suggested_action="Change approach or ask for help before accepting the phase.",
                        needs_user=latest.verdict in {GateVerdict.NEEDS_HUMAN, GateVerdict.UNSAFE},
                        evidence_refs=refs,
                        category=category,
                    )
                )
            elif latest.verdict == GateVerdict.FAIL:
                issues.append(
                    GoalIssue(
                        severity="p1",
                        area="gate",
                        summary=f"{phase.phase_id} latest review failed.",
                        detail=latest.summary,
                        suggested_action=_GATE_CATEGORY_ACTION.get(
                            category, "Fix review findings and rerun the phase review."
                        ),
                        evidence_refs=refs,
                        category=category,
                    )
                )
    return issues


def _still_waits(snapshot: GoalSnapshot, phase: Phase, review: GateResult) -> bool:
    """Whether a question that a needs_human review waited on is still open: one of the
    phase's own, or one of another phase that the review names."""
    named = {f.ref for f in review.all_findings if f.fact_type == GateFactType.OPEN_CHECKPOINT}
    named |= {
        f"{not_rechecked_phase_id(snapshot)}/{f.ref}"
        for f in review.all_findings
        if f.fact_type == GateFactType.NOT_RECHECKED
    }
    return any(
        checkpoint_waits_on_user(checkpoint)
        for other in snapshot.phases
        for checkpoint in other.checkpoints
        if other.phase_id == phase.phase_id
        or f"{other.phase_id}/{checkpoint.checkpoint_id}" in named
    )


def _unasked_not_rechecked(snapshot: GoalSnapshot, review: GateResult) -> str:
    """What a needs_human review said of checks the rerun left out, while the user has not
    been asked about them since: the agent's turn."""
    if review.verdict != GateVerdict.NEEDS_HUMAN:
        return ""
    asked_on = not_rechecked_phase_id(snapshot)
    return " ".join(
        f.message
        for f in review.all_findings
        if f.fact_type == GateFactType.NOT_RECHECKED
        and not any(
            c.checkpoint_id == f.ref and c.updated_at >= review.created_at
            for phase in snapshot.phases
            if phase.phase_id == asked_on
            for c in phase.checkpoints
        )
    )


def _revision_issues(snapshot: GoalSnapshot) -> list[GoalIssue]:
    """After a Discovery revision, say what has to be redone until it is."""
    if not snapshot.discovery_revisions or not snapshot.phases:
        return []
    if snapshot.discovery_revisions[-1].settled:
        return []
    first = snapshot.phases[0]
    revision = snapshot.discovery_revisions[-1]
    rereview = [p.phase_id for p in snapshot.phases[1:] if p.status == PhaseStatus.NEEDS_REVIEW]
    return [
        GoalIssue(
            severity="p1",
            area="state",
            summary=f"Discovery was revised: {revision.reason}.",
            suggested_action=(
                "Record what the user wants now (`goals assess pain`/`want`), re-confirm "
                f"{first.phase_id} with them"
                + (f", then re-review {', '.join(rereview)}." if rereview else ".")
            ),
        )
    ]


def _unproven_assumption_issues(
    snapshot: GoalSnapshot, phase: Phase, refs: list[str]
) -> list[GoalIssue]:
    """An accepted phase's load-bearing assumption that no check of it proves: the goal can't
    finish on it, so say so before the last review does."""
    statements = dict(proof_targets(snapshot, phase.phase_id)[0])
    return [
        GoalIssue(
            severity="p1",
            area="gate",
            summary=(
                f"{phase.phase_id} is accepted, but no check that ran and passed proves its "
                f"load-bearing assumption {finding.ref}: {statements[finding.ref]}."
            ),
            detail=finding.message,
            suggested_action=(
                f"Add an automated check covering {finding.ref} to {phase.phase_id}'s "
                f"evidence, run `goals phase verify {phase.phase_id}`, then review and "
                "accept it again."
            ),
            evidence_refs=refs,
        )
        for finding in unproven_assumptions(snapshot, phase)
    ]


def _unproven_property_issues(snapshot: GoalSnapshot, phase, refs: list[str]) -> list[GoalIssue]:
    """An accepted phase whose auto-proven desired property has no passing check.

    The gate enforces these, but a phase accepted by an older Goals (which didn't
    know about desired properties) or before the property was recorded slipped
    past it; the evidence is still in the log, so say so.
    """
    _, desired = proof_targets(snapshot, phase.phase_id)
    verifications = phase.evidence.verifications if phase.evidence is not None else []
    issues: list[GoalIssue] = []
    for property_id, statement in desired:
        if any(auto_check_proves(v, property_id, unattended_run()) for v in verifications):
            continue
        issues.append(
            GoalIssue(
                severity="p1",
                area="gate",
                summary=(
                    f"{phase.phase_id} was accepted without proving desired property "
                    f"{property_id}: {statement}."
                ),
                suggested_action=(
                    f"Add an automated check covering {property_id} to {phase.phase_id}'s "
                    f"evidence, run `goals phase verify {phase.phase_id}`, then review and "
                    "accept it again."
                ),
                evidence_refs=refs,
            )
        )
    return issues


def _ask_action(phase_id: str, checkpoint, label: str) -> str:
    from goals.checkpoint_workflows import current_host_session

    here = current_host_session()
    if checkpoint.asked_session and here and checkpoint.asked_session != here:
        return (
            f"It was asked in another session; re-ask it here with `goals checkpoint record "
            f"{phase_id} {checkpoint.checkpoint_id} --status needs_user`, then ask the user."
        )
    return f"Ask the user to answer checkpoint {checkpoint.checkpoint_id}: {label}."


def _checkpoint_issues(phase_id: str, checkpoints, refs: list[str]) -> list[GoalIssue]:
    issues: list[GoalIssue] = []
    for checkpoint in checkpoints:
        if not checkpoint.required:
            if checkpoint_is_asked(checkpoint):
                # Optional, but put to the user: they should see it's waiting,
                # since their next message is what answers it.
                label = checkpoint.title or checkpoint.checkpoint_id
                issues.append(
                    GoalIssue(
                        severity="p1",
                        area="checkpoint",
                        summary=f"{phase_id} optional question waiting on the user: {label}.",
                        detail=checkpoint.summary,
                        suggested_action=(
                            f"Ask the user to answer checkpoint {checkpoint.checkpoint_id}: {label}."
                        ),
                        needs_user=True,
                        evidence_refs=[*refs, *checkpoint.evidence_refs],
                    )
                )
            continue
        if checkpoint.status in {CheckpointStatus.PASSED, CheckpointStatus.WAIVED}:
            continue
        needs_user = checkpoint.needs_user or checkpoint.status == CheckpointStatus.NEEDS_USER
        label = checkpoint.title or checkpoint.checkpoint_id
        issues.append(
            GoalIssue(
                severity="p0",
                area="checkpoint",
                summary=f"{phase_id} checkpoint is not complete: {label}.",
                detail=checkpoint.summary
                or "A required checkpoint must pass or be waived before this phase can be accepted.",
                suggested_action=(
                    _ask_action(phase_id, checkpoint, label)
                    if needs_user
                    else f"Complete or waive checkpoint {checkpoint.checkpoint_id} before review."
                ),
                needs_user=needs_user,
                evidence_refs=[*refs, *checkpoint.evidence_refs],
            )
        )
    return issues


def _evidence_issues(phase_id: str, evidence, refs: list[str]) -> list[GoalIssue]:
    issues: list[GoalIssue] = []
    if evidence.acceptance_not_met:
        issues.append(
            GoalIssue(
                severity="p1",
                area="evidence",
                summary=f"{phase_id} has unmet acceptance criteria.",
                detail=", ".join(evidence.acceptance_not_met),
                suggested_action="Complete or explicitly defer unmet acceptance criteria.",
                evidence_refs=refs,
            )
        )
    if evidence.ambiguous:
        issues.append(
            GoalIssue(
                severity="p1",
                area="evidence",
                summary=f"{phase_id} has ambiguous acceptance criteria.",
                detail=", ".join(evidence.ambiguous),
                suggested_action="Resolve ambiguity with a reversible assumption or a user decision.",
                evidence_refs=refs,
            )
        )
    if not evidence.checks_run:
        issues.append(
            GoalIssue(
                severity="p1",
                area="evidence",
                summary=f"{phase_id} has no checks recorded.",
                suggested_action="Run the relevant checks and record them as phase evidence.",
                evidence_refs=refs,
            )
        )
    if evidence.confidence < 0.7:
        issues.append(
            GoalIssue(
                severity="p2",
                area="evidence",
                summary=f"{phase_id} evidence confidence is below 0.7.",
                detail=f"confidence={evidence.confidence:.0%}",
                suggested_action="Add proof or record the known gap before accepting this phase.",
                evidence_refs=refs,
            )
        )
    empty = empty_checks(evidence.verifications)
    if empty:
        # One issue per phase: `goals check` shows only the first few issues.
        names = ", ".join(check.verification_id for check in empty[:3])
        names += f" and {len(empty) - 3} more" if len(empty) > 3 else ""
        summary = (
            f"{phase_id} check {names} always succeeds, so it proves nothing."
            if len(empty) == 1
            else f"{phase_id} has {len(empty)} checks that always succeed, so they prove nothing "
            f"({names})."
        )
        issues.append(
            GoalIssue(
                severity="p2",
                area="evidence",
                summary=summary,
                detail="; ".join(
                    f"{check.verification_id} runs `{shown_command(check.command)}` and covers "
                    f"{check.covers}"
                    for check in empty[:3]
                )
                + ".",
                suggested_action=(
                    f"Replace {'it' if len(empty) == 1 else 'them'} with a command that fails when "
                    "the work is wrong (run the tests, "
                    f"or assert the output you expect), then run `goals phase verify {phase_id}`."
                ),
                evidence_refs=refs,
            )
        )
    return issues


def _decision_issues(snapshot: GoalSnapshot) -> list[GoalIssue]:
    issues: list[GoalIssue] = []
    for decision in snapshot.decisions:
        surfaced, reason = should_surface_decision(decision)
        if surfaced:
            issues.append(
                GoalIssue(
                    severity="p0" if decision.priority == "blocking" else "p1",
                    area="decision",
                    summary=decision.plain_summary,
                    detail=reason,
                    suggested_action=decision.suggested_reply
                    or f"I choose: {decision.recommendation}",
                    needs_user=True,
                    evidence_refs=decision.evidence_refs,
                )
            )
    return issues


def _source_issues(
    snapshot: GoalSnapshot,
    source_freshness: SourceFreshnessReport | None = None,
) -> list[GoalIssue]:
    issues = [
        GoalIssue(
            severity="p1",
            area="source",
            summary=f"Source-backed claim is unresolved: {claim.claim}",
            detail="The claim has no source or references a missing source.",
            suggested_action="Record the source or lower confidence before relying on this claim.",
            evidence_refs=[f"source:{source_id}" for source_id in claim.source_ids],
        )
        for claim in unresolved_claims(snapshot)
    ]
    for claim in snapshot.source_claims:
        if claim.confidence < 0.5:
            issues.append(
                GoalIssue(
                    severity="p2",
                    area="source",
                    summary=f"Source-backed claim has low confidence: {claim.claim}",
                    detail=f"confidence={claim.confidence:.0%}",
                    suggested_action="Find stronger evidence or mark the claim as uncertain.",
                    evidence_refs=[f"source:{source_id}" for source_id in claim.source_ids],
                )
            )
    freshness = source_freshness or analyze_source_freshness(snapshot)
    for finding in freshness.findings:
        issues.append(
            GoalIssue(
                severity=finding.severity,
                area="source",
                summary=finding.summary,
                detail=finding.detail,
                suggested_action=finding.suggested_action,
                needs_user=finding.needs_user,
                evidence_refs=finding.evidence_refs,
            )
        )
    return issues


def _capability_issues(
    snapshot: GoalSnapshot,
    capability: CapabilityCheckReport | None = None,
) -> list[GoalIssue]:
    report = capability or analyze_capabilities(snapshot)
    return [
        GoalIssue(
            severity=gap.severity,
            area="capability",
            summary=f"Capability gap: {gap.title}",
            detail=gap.detail,
            suggested_action=gap.suggested_action,
            needs_user=gap.needs_user,
            evidence_refs=gap.evidence_refs,
        )
        for gap in report.gaps
    ]


def _risk_issues(snapshot: GoalSnapshot) -> list[GoalIssue]:
    return [
        GoalIssue(
            severity="p1",
            area="risk",
            summary=f"Risk recorded: {risk}",
            suggested_action="Mitigate, accept, or convert this risk into a clear decision.",
        )
        for risk in snapshot.risks
    ]


def _architecture_issues(
    snapshot: GoalSnapshot,
    architecture: ArchitectureCheckReport | None = None,
) -> list[GoalIssue]:
    issues = [
        GoalIssue(
            severity="p2",
            area="architecture",
            summary=f"Architecture question remains: {question}",
            suggested_action="Answer or explicitly defer this architecture question.",
        )
        for question in (snapshot.architecture.questions if snapshot.architecture else [])
    ]
    report = architecture or analyze_code_architecture(snapshot, Path(snapshot.topology.worktree_path))
    issues.extend(
        GoalIssue(
            severity=finding.severity,
            area="architecture",
            summary=finding.summary,
            detail=finding.detail,
            suggested_action=finding.suggested_action,
            needs_user=finding.needs_user,
            evidence_refs=finding.evidence_refs,
        )
        for finding in report.findings
    )
    return issues


def _merge_readiness_issues(
    snapshot: GoalSnapshot,
    merge: MergeReadinessReport | None = None,
) -> list[GoalIssue]:
    report = merge or analyze_merge_readiness(snapshot)
    return [
        GoalIssue(
            severity=finding.severity,
            area="merge",
            summary=finding.summary,
            detail=finding.detail,
            suggested_action=finding.suggested_action,
            needs_user=finding.needs_user,
            evidence_refs=finding.evidence_refs,
        )
        for finding in report.findings
    ]


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique
