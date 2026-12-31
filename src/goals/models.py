from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

# v3 adds causal event metadata, engine-owned evidence proof fields, and
# skill-first runtime state. Loading tolerates older state through defaults, so
# this bump is a signal, not a hard gate.
SCHEMA_VERSION = 3

# Version of the portable, vendor-neutral goal-state spec written to `.goals/`.
# Bumped independently of the internal SCHEMA_VERSION because this is the
# external contract other agents (Claude Code, Codex, Cursor, ...) read.
# v3 leaves out raw check output and replaces local paths.
PORTABLE_SPEC_VERSION = 3


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GoalStatus(StrEnum):
    ACTIVE = "active"
    BLOCKED = "blocked"
    COMPLETE = "complete"
    FAILED = "failed"
    PAUSED = "paused"


class PhaseStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    NEEDS_REVIEW = "needs_review"
    ACCEPTED = "accepted"
    BLOCKED = "blocked"


class GateVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    BLOCKED = "blocked"
    NEEDS_HUMAN = "needs_human"
    UNSAFE = "unsafe"


class GateFactType(StrEnum):
    """Mechanical facts about a phase's proof state, derived purely from execution.

    The gate kernel emits these; it never names a human category. The rubric
    (``goals.rubric``) maps facts -> audience vocabulary at read-time, so the persisted
    record stores only facts and the vocabulary can evolve without rewriting proof
    history.
    """

    NO_EVIDENCE = "no_evidence"
    ACCEPTANCE_NOT_MET = "acceptance_not_met"
    AMBIGUOUS = "ambiguous"
    VERIFICATION_UNRUNNABLE = "verification_unrunnable"
    CHECK_FAILED = "check_failed"
    NO_PASSING_CHECK = "no_passing_check"
    MISSING_FALSIFIER = "missing_falsifier"
    CRITERION_UNVERIFIED = "criterion_unverified"
    STALE_PROOF = "stale_proof"
    NO_DECISION = "no_decision"
    NO_BUDGET = "no_budget"
    PRECONDITION_FAILED = "precondition_failed"
    NOT_RECHECKED = "not_rechecked"
    NO_KIND = "no_kind"
    OPEN_CHECKPOINT = "open_checkpoint"


class GateFindingCategory(StrEnum):
    """The human rubric a fact maps to — one swappable view (see ``goals.rubric``)."""

    GAP = "gap"
    BUG = "bug"
    VERIFICATION_MISS = "verification_miss"


class EventType(StrEnum):
    GOAL_CREATED = "goal_created"
    PHASE_STARTED = "phase_started"
    PHASE_EVIDENCE = "phase_evidence"
    PHASE_REVIEWED = "phase_reviewed"
    PHASE_ACCEPTED = "phase_accepted"
    PHASE_CHECKPOINT_RECORDED = "phase_checkpoint_recorded"
    PHASE_VERIFIED = "phase_verified"
    DECISION_REQUESTED = "decision_requested"
    DECISION_RECORDED = "decision_recorded"
    ASSUMPTION_RECORDED = "assumption_recorded"
    BREAKDOWN_RECORDED = "breakdown_recorded"
    ARCHITECTURE_UPDATED = "architecture_updated"
    SOURCE_RECORDED = "source_recorded"
    LEARNING_CAPTURED = "learning_captured"
    TOOL_HEALTH_RECORDED = "tool_health_recorded"
    USER_MESSAGE_RECORDED = "user_message_recorded"
    PAIN_POINT_RECORDED = "pain_point_recorded"
    DESIRED_PROPERTY_RECORDED = "desired_property_recorded"
    DISCOVERY_REVISED = "discovery_revised"
    # Keep new members at the end: an older Goals skips an event type it does not know.
    SESSION_NOTE_RECORDED = "session_note_recorded"
    GOAL_KIND_RECORDED = "goal_kind_recorded"
    DECISION_AT_STAKE_RECORDED = "decision_at_stake_recorded"
    BUDGET_RECORDED = "budget_recorded"
    PRECONDITION_RECORDED = "precondition_recorded"
    PRECONDITIONS_CHECKED = "preconditions_checked"
    CHECKS_RERUN = "checks_rerun"


class SessionNote(BaseModel):
    """Where a session stopped and what comes next, written by `goals note` for the next session.

    Lives only in the event log (``session_note_recorded``). The snapshot does not
    keep it, so goal.json and goal-state.json are unchanged; HANDOFF.md and
    `goals next` read the latest one back from the log.
    """

    model_config = ConfigDict(extra="forbid")

    stopped: str
    next: str
    tried: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    phase_id: str | None = None


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(default_factory=lambda: str(uuid4()))
    schema_version: int = SCHEMA_VERSION
    goal_id: str
    event_type: EventType
    timestamp: str = Field(default_factory=utc_now)
    actor: str = "goals-cli"
    caused_by: str | None = None
    trace_id: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    # The agent session that wrote it (set by the event store): its id, "agent" when the
    # shell is only marked as one, or "" for a shell with neither.
    host_session: str = ""


class CheckpointKind(StrEnum):
    EVIDENCE = "evidence"
    HUMAN_VALIDATION = "human_validation"
    APPROVAL = "approval"
    EXTERNAL_REVIEW = "external_review"
    UNDERSTANDING = "understanding"
    HANDOFF = "handoff"
    CUSTOM = "custom"


class CheckpointStatus(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    BLOCKED = "blocked"
    NEEDS_USER = "needs_user"
    WAIVED = "waived"


class PhaseCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str
    kind: CheckpointKind = CheckpointKind.CUSTOM
    title: str
    status: CheckpointStatus = CheckpointStatus.PENDING
    required: bool = True
    needs_user: bool = False
    summary: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    decision_refs: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    notes: str = ""
    # How a user checkpoint was closed: the recorded reply it cites, or an
    # explicit agent claim with no recorded reply (shown as "not verified").
    user_message_id: str = ""
    unverified: bool = False
    # The cited reply could not be looked up in Claude Code's own transcript.
    reply_not_found: bool = False
    # Sticky: once a checkpoint is the user's to answer it stays that way, so no
    # later update (kind, status, needs_user) can turn it into an agent-closable one.
    user_owned: bool = False
    # When (and from which host session) it was last put to the user: only a
    # reply after asked_at — from that session, when known — can close it.
    asked_at: str = ""
    asked_session: str = ""
    # What was put to the user when last asked (its summary then), kept after it
    # closes: a later closing summary is the agent's account, this is the question.
    asked_summary: str = ""
    # How many user messages the log held when it was last put to the user: those can't
    # answer it, whatever time they carry. Set on replay from the order of the log, never
    # saved, so goal.json and the events are unchanged for an older Goals.
    messages_before_ask: int = Field(default=0, exclude=True)


class PhaseProtocol(BaseModel):
    """Structured loop protocol metadata attached to a runtime phase."""

    model_config = ConfigDict(extra="forbid")

    termination_conditions: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    validation_profiles: list[str] = Field(default_factory=list)


class PreconditionResult(BaseModel):
    """What the engine keeps of one run of a precondition: never the command or its output.

    A precondition's output can hold paths, environment values or secrets, so only a hash
    of it is stored.
    """

    model_config = ConfigDict(extra="forbid")

    precondition_id: str
    # Which command ran: a result says nothing about a precondition changed since.
    command_sha256: str = ""
    passed: bool
    exit_code: int | None = None
    output_sha256: str = ""


class RerunResult(BaseModel):
    """What the engine keeps of one check run again: never the command or its output."""

    model_config = ConfigDict(extra="forbid")

    phase_id: str
    # The evidence the check belonged to: a result says nothing about newer evidence.
    proof_revision: str = ""
    verification_id: str
    passed: bool
    exit_code: int | None = None
    output_sha256: str = ""


class Phase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase_id: str
    title: str
    goal: str
    status: PhaseStatus = PhaseStatus.PENDING
    acceptance_criteria: list[str] = Field(default_factory=list)
    protocol: PhaseProtocol = Field(default_factory=PhaseProtocol)
    evidence: "Evidence | None" = None
    reviews: list["GateResult"] = Field(default_factory=list)
    checkpoints: list[PhaseCheckpoint] = Field(default_factory=list)
    # Written by the review gate only, and left out of the portable spec.
    precondition_results: list[PreconditionResult] = Field(default_factory=list)
    # The id of the last event that recorded or ran this phase's evidence (set on replay).
    # A verdict, check result or accept that was worked out from an earlier one is refused.
    proof_revision: str = ""


class WorktreeLease(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["single", "parallel", "swarm", "rewrite"] = "single"
    base_repo: str
    base_branch: str
    worktree_path: str
    branch: str
    created_at: str = Field(default_factory=utc_now)


class Verification(BaseModel):
    """One check that earns trust by execution, not narration.

    ``covers`` names what this proves: a criterion id (e.g. ``P1.C1``), legacy
    acceptance criterion text, or an assumption id (e.g. ``A-1234``). An ``auto`` verification is a runnable
    ``command``; the engine — never the agent — runs it via ``goals phase verify``
    and sets ``ran``/``passed`` from the real exit code, so a passing result cannot
    be fabricated. A ``manual`` verification is for the genuinely non-automatable
    (e.g. a visual check) and must carry a ``rationale``. ``production`` and
    ``waived`` are explicit non-local coverage markers and must also explain why
    no local automated proof is appropriate.
    """

    model_config = ConfigDict(extra="forbid")

    verification_id: str = Field(default_factory=lambda: f"V-{uuid4().hex[:8]}")
    covers: str
    kind: Literal["auto", "manual", "production", "waived"] = "auto"
    command: str = ""
    rationale: str = ""
    ran: bool = False
    passed: bool = False
    output_excerpt: str = ""
    ran_at: str = ""
    exit_code: int | None = None
    output_sha256: str = ""
    # Files the check reads, relative to the goal's folder. The paths are declared; the
    # hashes are the engine's (taken just before the check ran). A changed or missing
    # file makes a passing check stale: see ``goals.proof_inputs``.
    inputs: list[str] = Field(default_factory=list)
    input_sha256: dict[str, str] = Field(default_factory=dict)
    # Engine-owned: it passed when verified and failed when run again before the goal
    # finished. Only verifying it again, or new evidence, clears this.
    rerun_failed: bool = False


class EvidenceArtifact(BaseModel):
    """A content identity for a workspace artifact used as phase evidence.

    Artifacts are written by the engine during verification, not trusted from an
    agent-authored evidence JSON. ``missing``/``error`` let strict validation
    explain why a referenced changed file could not be hashed.
    """

    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str = ""
    size_bytes: int = 0
    hashed_at: str = Field(default_factory=utc_now)
    missing: bool = False
    error: str = ""


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changed_files: list[str] = Field(default_factory=list)
    checks_run: list[str] = Field(default_factory=list)
    verifications: list[Verification] = Field(default_factory=list)
    artifacts: list[EvidenceArtifact] = Field(default_factory=list)
    acceptance_met: list[str] = Field(default_factory=list)
    acceptance_not_met: list[str] = Field(default_factory=list)
    ambiguous: list[str] = Field(default_factory=list)
    known_gaps: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    notes: str = ""


class ToolHealthCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    capability: str
    status: Literal["ok", "missing", "unhealthy", "fallback"] = "missing"
    detail: str = ""
    fallback: str = ""
    recorded_at: str = Field(default_factory=utc_now)


class ToolHealthReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    summary: str
    checks: list[ToolHealthCheck] = Field(default_factory=list)
    recorded: bool = False


class SkillCapabilityFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability: str
    status: Literal["installed", "bundled-only", "other-agent", "quarantined", "unknown"]
    skill: str = ""
    detail: str = ""
    suggested_action: str = ""


class SkillCapabilityReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str
    passed: bool
    summary: str
    findings: list[SkillCapabilityFinding] = Field(default_factory=list)
    user_choices: list[str] = Field(default_factory=list)


# Facts that always identify a specific verification or assumption — the kernel sets
# ``ref`` for these, and machine consumers may rely on it being present.
_REF_BEARING_FACTS = frozenset(
    {
        GateFactType.VERIFICATION_UNRUNNABLE,
        GateFactType.CHECK_FAILED,
        GateFactType.MISSING_FALSIFIER,
        GateFactType.CRITERION_UNVERIFIED,
        GateFactType.STALE_PROOF,
        GateFactType.PRECONDITION_FAILED,
        GateFactType.NOT_RECHECKED,
        GateFactType.OPEN_CHECKPOINT,
    }
)


class GateFinding(BaseModel):
    """One typed reason a phase is not acceptable: a mechanical fact plus its message.

    ``fact_type`` is the kernel's machine-readable signal; ``message`` is the verbatim
    human line (also mirrored into ``GateResult.p0`` for back-compat); ``ref`` carries the
    verification or assumption id when one applies, for machine consumers.
    """

    model_config = ConfigDict(extra="forbid")

    fact_type: GateFactType
    message: str
    ref: str = ""
    #: Only the user can settle it, no fix by the agent. For the verdict; never saved.
    waits_on_user: bool = Field(default=False, exclude=True)

    @model_validator(mode="after")
    def _ref_present_for_ref_bearing_facts(self) -> GateFinding:
        # Enforce the kernel's invariant at the type boundary: a fact that names a
        # specific verification/assumption must carry its id, so a regression that
        # forgets ``ref`` fails loudly instead of silently shipping a finding a machine
        # consumer can't resolve. (The reverse is intentionally not constrained.)
        if self.fact_type in _REF_BEARING_FACTS and not self.ref.strip():
            raise ValueError(f"{self.fact_type} finding requires a non-empty ref.")
        return self


#: Fact types added after the first eight. An older Goals refuses to load a review that
#: lists one under ``findings``, but drops a field it does not know, so these are saved apart.
_ADDED_FACTS = frozenset(
    {
        GateFactType.STALE_PROOF,
        GateFactType.NO_DECISION,
        GateFactType.NO_BUDGET,
        GateFactType.PRECONDITION_FAILED,
        GateFactType.NOT_RECHECKED,
        GateFactType.NO_KIND,
        GateFactType.OPEN_CHECKPOINT,
    }
)


class GateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate_id: str
    verdict: GateVerdict
    summary: str
    p0: list[str] = Field(default_factory=list)
    p1: list[str] = Field(default_factory=list)
    p2: list[str] = Field(default_factory=list)
    findings: list[GateFinding] = Field(default_factory=list)
    added_findings: list[GateFinding] = Field(default_factory=list)
    # ``Phase.proof_revision`` of the evidence this review judged.
    proof_revision: str = ""
    attempts: int = 1
    created_at: str = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _keep_added_facts_apart(self) -> GateResult:
        if any(finding.fact_type in _ADDED_FACTS for finding in self.findings):
            self.added_findings = [
                *self.added_findings,
                *[f for f in self.findings if f.fact_type in _ADDED_FACTS],
            ]
            self.findings = [f for f in self.findings if f.fact_type not in _ADDED_FACTS]
        return self

    @property
    def all_findings(self) -> list[GateFinding]:
        """Every typed finding: read this, not one of the two saved lists."""
        return [*self.added_findings, *self.findings]


class DecisionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    explanation: str
    tradeoffs: list[str] = Field(default_factory=list)
    reversible: bool = False
    reversal_plan: str = ""
    risk: Literal["low", "medium", "high"] = "medium"


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str = Field(default_factory=lambda: f"D-{uuid4().hex[:8]}")
    title: str
    plain_summary: str
    why_it_matters: str
    recommendation: str
    options: list[DecisionOption]
    confidence: float = 0.0
    priority: Literal["blocking", "important", "later"] = "important"
    suggested_reply: str = ""
    technical_details: str = ""
    what_we_know: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    uncertainty: list[str] = Field(default_factory=list)


class DecisionContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_objective: str
    goal_status: str
    current_phase: str | None = None
    accepted_phases: list[str] = Field(default_factory=list)
    checks_run: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    known_gaps: list[str] = Field(default_factory=list)
    prior_decisions: list[str] = Field(default_factory=list)
    source_claims: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    learnings: list[str] = Field(default_factory=list)
    personalization: "PersonalizationContext | None" = None


class DecisionExplanation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["basic", "detailed", "technical"]
    surfaced_to_user: bool
    reason_for_surface: str
    markdown: str
    decision: Decision
    context: DecisionContext


class DecisionBriefItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str
    title: str
    plain_summary: str
    why_user_needed: str
    recommendation: str
    suggested_reply: str
    confidence: float = 0.0
    highest_risk: Literal["low", "medium", "high"] = "medium"
    all_options_reversible: bool = False
    option_summaries: list[str] = Field(default_factory=list)
    what_happens_next: str
    known_context: list[str] = Field(default_factory=list)
    uncertainty: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class DecisionBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    waiting_on_user: bool
    summary: str
    user_decisions: list[DecisionBriefItem] = Field(default_factory=list)
    agent_handled_count: int = 0
    agent_handled_summary: str = ""


class GoalBriefAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    plain_summary: str
    why_it_matters: str = ""
    suggested_reply: str = ""
    what_happens_next: str = ""
    priority: Literal["blocking", "important", "later"] = "important"
    source: Literal[
        "capability",
        "checkpoint",
        "decision",
        "issue",
        "merge",
        "proof",
        "state",
    ] = "issue"
    evidence_refs: list[str] = Field(default_factory=list)


class CurrentCheckpointBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    phase_id: str
    phase_title: str
    checkpoint_id: str = ""
    checkpoint_title: str = ""
    status: str
    waiting_on: Literal["you", "agent", "no one"]
    why_it_matters: str
    what_changed: str
    proof: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    next_safe_step: str
    evidence_refs: list[str] = Field(default_factory=list)
    decision_refs: list[str] = Field(default_factory=list)


class GoalBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    objective: str
    status: str
    current_step: str
    waiting_on: Literal["you", "agent", "no one"]
    summary: str
    progress: str
    proof: str
    # How this goal's checks were made, e.g. 'Checks: 3 run by the engine, 1 by hand (P4.C3), 0 waived'.
    # Defaulted so any code that builds a GoalBrief without it keeps working.
    proof_mix: str = ""
    # Warnings about weak proof, such as a check whose command always succeeds. Display only.
    proof_warnings: list[str] = Field(default_factory=list)
    current_checkpoint: CurrentCheckpointBrief | None = None
    user_actions: list[GoalBriefAction] = Field(default_factory=list)
    agent_actions: list[GoalBriefAction] = Field(default_factory=list)
    technical_details: list[str] = Field(default_factory=list)


class PermissionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: str
    label: str
    description: str
    match: list[str] = Field(default_factory=list)
    decision: Literal["allow", "agent_decide", "ask_user", "deny"] = "agent_decide"
    risk: Literal["low", "medium", "high"] = "low"
    user_question: str = ""
    agent_action: str = ""


class PermissionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_kind: Literal["skill", "plugin", "adapter", "agent", "gate", "command", "other"]
    subject_name: str
    action: str = ""
    decision: Literal["allow", "agent_decide", "ask_user", "deny"] = "agent_decide"
    risk: Literal["low", "medium", "high"] = "low"
    needs_user: bool = False
    unsafe: bool = False
    policy_id: str = ""
    reason: str
    user_question: str = ""
    agent_action: str = ""


class PermissionPolicyReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    decisions: list[PermissionDecision] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)
    agent_actions: list[str] = Field(default_factory=list)


class SourceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(default_factory=lambda: f"SRC-{uuid4().hex[:8]}")
    title: str
    locator: str = ""
    source_type: Literal[
        "url",
        "file",
        "interview",
        "dataset",
        "document",
        "observation",
        "other",
    ] = "other"
    summary: str = ""
    credibility: Literal["low", "medium", "high"] = "medium"
    added_at: str = Field(default_factory=utc_now)


class SourceClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str
    source_ids: list[str] = Field(default_factory=list)
    confidence: float = 0.0


class JudgementRecord(BaseModel):
    """A decision the user (or agent) actually made during the goal.

    This is the durable record of *what was decided* — distinct from a surfaced
    ``Decision`` (which only requests input). The dashboard displays these as a
    read-only judgement log, and they are the substrate for later learning a
    user's judgement style for autonomous execution.
    """

    model_config = ConfigDict(extra="forbid")

    judgement_id: str = Field(default_factory=lambda: f"JDG-{uuid4().hex[:8]}")
    question: str
    choice: str
    rationale: str = ""
    decided_by: Literal["user", "agent"] = "user"
    reversible: bool = True
    phase_id: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    profile_claim_ids: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    recorded_at: str = Field(default_factory=utc_now)


# Who the building-journey explanation is written for. The agent authors the
# always-visible base `statement` at a high-school reading level; `college` and
# `hobbyist` are optional richer framings layered on top (see `journey.reframe`).
Audience = Literal["high_school", "college", "hobbyist"]


class Assumption(BaseModel):
    """A plain-English assumption the agent is leaning on while building.

    The atom of the building journey: "I'm assuming X (``building``) in order to
    make progress on Y (``toward``)." Recorded so a non-technical reader can trace
    *why* the agent did something. ``depends_on`` marks the load-bearing ones —
    the assumptions whose failure would unravel the work (PACERS: "know which ones
    your solution depends on"). ``status`` lets a later event flip an assumption to
    ``validated`` or ``broken`` without losing the original call.
    """

    model_config = ConfigDict(extra="forbid")

    assumption_id: str = Field(default_factory=lambda: f"A-{uuid4().hex[:8]}")
    statement: str
    building: str = ""
    toward: str = ""
    depends_on: bool = False
    status: Literal["holding", "validated", "broken"] = "holding"
    confidence: float = 0.0
    reversible: bool = True
    phase_id: str | None = None
    audience_notes: dict[str, str] = Field(default_factory=dict)
    recorded_at: str = Field(default_factory=utc_now)


class Subproblem(BaseModel):
    """One branch of a problem breakdown: a sub-problem and how it's tackled."""

    model_config = ConfigDict(extra="forbid")

    statement: str
    solves: str = ""
    tasks: list[str] = Field(default_factory=list)
    # What these tasks add to the answers that already exist (research goals).
    adds: str = ""
    assumption_ids: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    audience_notes: dict[str, str] = Field(default_factory=dict)


class UserMessage(BaseModel):
    """The user's own typed message, recorded by a host hook while a goal waits on them.

    Only the host (e.g. Claude Code's UserPromptSubmit hook) writes these — the
    agent never authors one through a normal command — so a checkpoint that cites
    one shows the user's actual words instead of the agent's claim that they
    agreed. Recorded verbatim (truncated) and kept local: never exported.
    """

    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(default_factory=lambda: f"UM-{uuid4().hex[:8]}")
    text: str
    recorded_at: str = Field(default_factory=utc_now)
    source: str = "user-prompt-hook"
    session_id: str = ""


class PainPoint(BaseModel):
    """Something that hurts the user today, in plain words — the *why* behind a goal.

    Recorded in Discovery before any solution is proposed. Kept local: never
    exported to the portable spec or copied into cross-project user memory.
    """

    model_config = ConfigDict(extra="forbid")

    pain_id: str = Field(default_factory=lambda: f"PP-{uuid4().hex[:8]}")
    statement: str
    status: Literal["active", "superseded"] = "active"
    recorded_at: str = Field(default_factory=utc_now)


class DesiredProperty(BaseModel):
    """How the finished thing should feel or behave, and how the run proves it.

    ``proof="auto"``: the bound phase's review needs an engine-run automated check
    whose ``covers`` is this id. ``proof="user"``: only the user can judge it, so a
    user checkpoint with this id on the bound phase (by default the last) must be
    closed on their reply before that phase can be accepted.
    """

    model_config = ConfigDict(extra="forbid")

    property_id: str = Field(default_factory=lambda: f"DP-{uuid4().hex[:8]}")
    statement: str
    proof: Literal["auto", "user"]
    phase_id: str
    status: Literal["active", "superseded"] = "active"
    recorded_at: str = Field(default_factory=utc_now)


class DiscoveryRevision(BaseModel):
    """The user's understanding shifted mid-goal, so Discovery starts over.

    Replaying it supersedes the recorded pain points and desired properties,
    reopens the first phase for a fresh "yes", and sends later accepted phases
    back for review against the new framing.
    """

    model_config = ConfigDict(extra="forbid")

    reason: str
    revised_at: str = Field(default_factory=utc_now)
    # Derived on replay, never authored: whether the user has re-confirmed the
    # first phase since, and which breakdowns belong to the old framing.
    settled: bool = False
    earlier_breakdowns: list[str] = Field(default_factory=list)


class ProblemBreakdown(BaseModel):
    """The Assess output: how the agent broke a goal or phase into sub-problems.

    Captures the critical-thinking pass — the rephrased problem, the 5-Whys chain
    to the root, a Pause note (did the agent check it wasn't just satisficing?),
    the sub-problems with their tasks and open questions, and an optional system
    view for recurring problems. Keyed by ``breakdown_id`` so re-running Assess on
    a phase replaces rather than duplicates.
    """

    model_config = ConfigDict(extra="forbid")

    breakdown_id: str = Field(default_factory=lambda: f"BD-{uuid4().hex[:8]}")
    phase_id: str | None = None
    problem: str
    whys: list[str] = Field(default_factory=list)
    pause_note: str = ""
    subproblems: list[Subproblem] = Field(default_factory=list)
    system_view: str = ""
    audience_notes: dict[str, str] = Field(default_factory=dict)
    recorded_at: str = Field(default_factory=utc_now)


UserPreferenceArea = Literal[
    "risk",
    "communication",
    "workflow",
    "technical",
    "decision",
    "other",
]


class JudgementObservation(BaseModel):
    """One situated decision observed while a goal ran — NOT a causal rule.

    Records *what* was decided and the observable *context* it was decided in,
    plus an optional note in the user's own words. Goals never infers *why* the
    user chose something (people confabulate reasons; self-reported causes are
    unreliable). A reason is stored only when the user actually states one, and
    is then marked ``provenance="stated"``. Scoped to its ``goal_id``: a choice
    made for one goal is an observation, never a standing rule for the next.
    """

    model_config = ConfigDict(extra="forbid")

    goal_id: str = ""
    area: UserPreferenceArea = "decision"
    choice: str = ""
    context: str = ""
    note: str = ""
    # "stated" only when the note is the user's own words. Agent-recorded
    # rationale (e.g. a `--why` flag) stays "observed" — we never attribute a
    # reason to the user that they did not actually say.
    provenance: Literal["observed", "stated"] = "observed"
    # Conditioning metadata: whether the choice was reversible and which phase it
    # was made in. These let memory answer "how does this user decide about
    # risky/irreversible things" instead of just "what string did they pick".
    # ``None`` when not recorded (e.g. a hand-written or legacy line).
    reversible: bool | None = None
    phase_id: str = ""
    # Date the decision was observed (YYYY-MM-DD). File order preserves
    # intra-day ordering; the log is append-only.
    created_at: str = Field(default_factory=lambda: utc_now()[:10])


class Preference(BaseModel):
    """A durable, user-owned preference that steers how Goals auto-executes.

    These live in a plain-Markdown file the user can edit or delete by hand.
    A preference exists only because the user stated or confirmed it — Goals
    never promotes an observation to a preference silently.
    """

    model_config = ConfigDict(extra="forbid")

    area: UserPreferenceArea = "decision"
    text: str


class UserMemory(BaseModel):
    """Aggregate view of the two human-editable memory files."""

    model_config = ConfigDict(extra="forbid")

    preferences: list[Preference] = Field(default_factory=list)
    observations: list[JudgementObservation] = Field(default_factory=list)


class AutonomySignals(BaseModel):
    """How the user's confirmed preferences should modulate the ask-vs-act gate.

    Derived from `preferences.md`. These can only ever make Goals ask *more*
    (tighten) or, within already-safe bounds, relax — they can NEVER hide a
    high-risk or irreversible decision (that floor lives in
    ``should_surface_decision`` and is preference-immune).
    """

    model_config = ConfigDict(extra="forbid")

    # Tightening signals (always safe): surface even borderline decisions.
    confirm_irreversible: bool = False
    confirm_risky: bool = False
    # Relaxing signal (informational; never lowers the safety floor): the user is
    # comfortable letting the agent decide reversible / low-risk things itself.
    autonomous_when_reversible: bool = False
    # The preference texts that produced these signals, for a plain-language "why".
    sources: list[str] = Field(default_factory=list)


class PersonalizationContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = ""
    claim_ids: list[str] = Field(default_factory=list)
    guidance: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    autonomy: AutonomySignals | None = None


class SourceFreshnessFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: Literal["p0", "p1", "p2"]
    source_id: str
    title: str
    source_type: str = "other"
    summary: str
    detail: str = ""
    age_days: int | None = None
    max_age_days: int | None = None
    claim_refs: list[str] = Field(default_factory=list)
    suggested_action: str = ""
    needs_user: bool = False
    evidence_refs: list[str] = Field(default_factory=list)


class SourceFreshnessReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    passed: bool
    summary: str
    findings: list[SourceFreshnessFinding] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)
    agent_actions: list[str] = Field(default_factory=list)


class CapabilityNeed(BaseModel):
    """A capability the current goal or phase appears to need.

    This is deliberately small and derived-first. Agents can supply explicit needs
    at the CLI boundary, while Goals can infer obvious ones from the objective,
    acceptance criteria, and recorded gaps. The model is safe to persist later but
    does not require new event types for V1.
    """

    model_config = ConfigDict(extra="forbid")

    need_id: str
    title: str
    category: Literal[
        "browser",
        "skill",
        "tool",
        "external_service",
        "data",
        "approval",
        "other",
    ] = "other"
    required: bool = True
    phase_id: str | None = None
    query: str = ""
    reason: str = ""
    preferred_agents: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class CapabilityMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    sources: list[str] = Field(default_factory=list)
    agents: list[str] = Field(default_factory=list)
    path: str = ""


class CapabilityGap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    need_id: str
    title: str
    category: str = "other"
    severity: Literal["p0", "p1", "p2"] = "p1"
    status: Literal[
        "available",
        "needs_install",
        "missing_for_agent",
        "missing",
        "unknown",
    ] = "unknown"
    required: bool = True
    needs_user: bool = False
    detail: str = ""
    suggested_action: str = ""
    matches: list[CapabilityMatch] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class CapabilityCheckReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    adapter: Literal["auto", "claude", "codex"] = "auto"
    passed: bool
    summary: str
    needs: list[CapabilityNeed] = Field(default_factory=list)
    gaps: list[CapabilityGap] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)
    agent_actions: list[str] = Field(default_factory=list)


class SelfEvolutionEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: str = Field(default_factory=lambda: f"M-{uuid4().hex[:8]}")
    kind: Literal["friction", "gap", "learning", "success"] = "learning"
    area: Literal[
        "adapter",
        "architecture",
        "dashboard",
        "decision",
        "docs",
        "ecosystem",
        "gate",
        "phase",
        "safety",
        "skill",
        "test",
        "other",
    ] = "other"
    note: str
    severity: Literal["low", "medium", "high"] = "medium"
    goal_id: str = ""
    phase_id: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now)


class SelfEvolutionSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suggestion_id: str = Field(default_factory=lambda: f"S-{uuid4().hex[:8]}")
    area: str
    title: str
    plain_summary: str
    recommended_change: str
    occurrences: int
    severity: Literal["low", "medium", "high"] = "medium"
    evidence_refs: list[str] = Field(default_factory=list)
    #: Ids of the memory notes this suggestion was derived from, oldest first.
    entry_ids: list[str] = Field(default_factory=list)
    user_visible: bool = False
    suggested_command: str = ""


class SelfEvolutionMemory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION
    entries: list[SelfEvolutionEntry] = Field(default_factory=list)
    updated_at: str = Field(default_factory=utc_now)


class MemorySyncCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(default_factory=lambda: f"MS-{uuid4().hex[:8]}")
    source_label: str
    area: str
    title: str
    plain_summary: str
    recommended_change: str
    occurrences: int
    severity: Literal["low", "medium", "high"] = "medium"
    suggested_command: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    skip_reason: str = ""


class MemorySyncPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_path: str
    source_label: str
    target_path: str
    dry_run: bool = True
    include_private: bool = False
    candidates: list[MemorySyncCandidate] = Field(default_factory=list)
    skipped: list[MemorySyncCandidate] = Field(default_factory=list)
    imported_count: int = 0
    summary: str
    agent_actions: list[str] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)


class ArchitectureNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    label: str
    plain_summary: str
    status: Literal["planned", "in_progress", "built", "blocked", "deferred", "removed"] = "planned"
    owner_phase: str | None = None
    user_value: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    technical_notes: list[str] = Field(default_factory=list)


class ArchitectureEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_node: str
    to_node: str
    relation: str = "leads_to"
    plain_summary: str = ""


class GoalArchitectureMap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    overview: str
    nodes: list[ArchitectureNode] = Field(default_factory=list)
    edges: list[ArchitectureEdge] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    updated_at: str = Field(default_factory=utc_now)


class ArchitectureBriefItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    label: str
    status: Literal["planned", "in_progress", "built", "blocked", "deferred", "removed"]
    plain_summary: str
    owner_phase: str | None = None
    user_value: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    review_focus: str


class ArchitectureBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    summary: str
    status_counts: dict[str, int] = Field(default_factory=dict)
    review_focus: list[str] = Field(default_factory=list)
    evidence_gaps: list[ArchitectureBriefItem] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


class ArchitectureCheckFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: Literal["p0", "p1", "p2"]
    area: Literal["coverage", "evidence", "map"]
    summary: str
    detail: str = ""
    suggested_action: str = ""
    needs_user: bool = False
    evidence_refs: list[str] = Field(default_factory=list)


class ArchitectureCheckReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    passed: bool
    summary: str
    findings: list[ArchitectureCheckFinding] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)
    agent_actions: list[str] = Field(default_factory=list)


class ParallelWorktreeInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    branch: str
    head: str = ""
    dirty: bool = False
    changed_files: list[str] = Field(default_factory=list)
    migration_files: list[str] = Field(default_factory=list)
    ahead_base: int = 0
    behind_base: int = 0


class ParallelMergeScan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_branch: str
    active_branch: str
    active_changed_files: list[str] = Field(default_factory=list)
    active_migration_files: list[str] = Field(default_factory=list)
    sibling_worktrees: list[ParallelWorktreeInfo] = Field(default_factory=list)
    overlapping_files: list[str] = Field(default_factory=list)
    overlapping_migrations: list[str] = Field(default_factory=list)


class MergeReadinessFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: Literal["p0", "p1", "p2"]
    area: Literal["migration", "branch", "parallel", "evidence", "decision", "architecture"]
    summary: str
    detail: str = ""
    suggested_action: str = ""
    needs_user: bool = False
    evidence_refs: list[str] = Field(default_factory=list)
    risk_status: Literal[
        "unknown",
        "blocker",
        "accepted-risk",
        "intentional-scope-limit",
        "production-follow-up",
    ] = "unknown"
    decision_refs: list[str] = Field(default_factory=list)


class MergeReadinessReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    passed: bool
    summary: str
    findings: list[MergeReadinessFinding] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)
    agent_actions: list[str] = Field(default_factory=list)
    parallel_scan: ParallelMergeScan | None = None


class GoalIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: Literal["p0", "p1", "p2"]
    area: Literal[
        "architecture",
        "capability",
        "decision",
        "checkpoint",
        "evidence",
        "gate",
        "merge",
        "phase",
        "source",
        "state",
        "risk",
    ]
    summary: str
    detail: str = ""
    suggested_action: str = ""
    needs_user: bool = False
    evidence_refs: list[str] = Field(default_factory=list)
    # Read-time rubric tag for gate issues (None for non-gate or pre-rubric reviews).
    category: GateFindingCategory | None = None


class GoalIssueReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal_id: str
    passed: bool
    summary: str
    issues: list[GoalIssue] = Field(default_factory=list)
    user_questions: list[str] = Field(default_factory=list)
    agent_actions: list[str] = Field(default_factory=list)


class PhaseSkill(BaseModel):
    """A bundled workflow skill the agent should load for the current phase.

    ``invoke`` is the name the agent's host accepts, ``how`` says what to do with it, and
    ``path`` is the skill's SKILL.md, the fallback when the host does not list it.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    when: str
    invoke: str
    how: str
    path: str


class ModeAPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapter: Literal["claude", "codex"]
    adapter_ready: bool = False
    adapter_detail: str = ""
    goal_file: str
    dashboard_file: str
    architecture_file: str
    current_phase: str
    phase_title: str
    phase_goal: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    skills: list[PhaseSkill] = Field(default_factory=list)
    recommended_checks: list[str] = Field(default_factory=list)
    memory_suggestions: list[SelfEvolutionSuggestion] = Field(default_factory=list)
    evidence_file: str
    evidence_template: Evidence
    prompt: str


class GoalBudget(BaseModel):
    """What a goal may spend before someone asks whether it is still worth it."""

    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(gt=0)
    hours: float = Field(gt=0, allow_inf_nan=False)
    finish: str
    recorded_at: str = Field(default_factory=utc_now)


class Precondition(BaseModel):
    """A command that must succeed before the question can be decided on this machine."""

    model_config = ConfigDict(extra="forbid")

    precondition_id: str = Field(default_factory=lambda: f"PC-{uuid4().hex[:8]}")
    command: str
    question: str
    recorded_at: str = Field(default_factory=utc_now)


class GoalSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION
    goal_id: str
    objective: str
    why: str = ""
    definition_of_done: list[str] = Field(default_factory=list)
    status: GoalStatus = GoalStatus.ACTIVE
    autonomy: Literal["careful", "standard", "fast", "swarm"] = "standard"
    # A research goal asks for an answer, review or evaluation; a build goal for a thing.
    kind: Literal["research", "build"] = "build"
    # True once `goals assess kind` has said which; a new goal must say before Execute.
    kind_recorded: bool = False
    # The decision that changes with the answer (research goals).
    decision_at_stake: str = ""
    budget: GoalBudget | None = None
    # True on goals made by `goals start` and `goals create`: they need a budget to pass
    # the gates. A goal stored before budgets has no such field, and one made by
    # `goals run` is bounded by the run's caps; both are only warned.
    budget_required: bool = False
    preconditions: list[Precondition] = Field(default_factory=list)
    topology: WorktreeLease
    phases: list[Phase]
    current_phase: str | None = None
    decisions: list[Decision] = Field(default_factory=list)
    judgements: list[JudgementRecord] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    breakdowns: list[ProblemBreakdown] = Field(default_factory=list)
    user_messages: list[UserMessage] = Field(default_factory=list)
    pain_points: list[PainPoint] = Field(default_factory=list)
    desired_properties: list[DesiredProperty] = Field(default_factory=list)
    discovery_revisions: list[DiscoveryRevision] = Field(default_factory=list)
    # Every user reply any checkpoint has ever been closed on (derived on replay):
    # a reply answers one question, even after that checkpoint is reopened.
    cited_message_ids: list[str] = Field(default_factory=list)
    sources: list[SourceRecord] = Field(default_factory=list)
    source_claims: list[SourceClaim] = Field(default_factory=list)
    architecture: GoalArchitectureMap | None = None
    tool_health: list[ToolHealthCheck] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    learnings: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    last_updated: str = Field(default_factory=utc_now)
    event_count: int = 0


Phase.model_rebuild()
DecisionContext.model_rebuild()


class PortableExport(BaseModel):
    """Result of writing the portable, committable goal spec to `.goals/`."""

    model_config = ConfigDict(extra="forbid")

    spec_version: int
    goal_id: str
    state_path: str
    markdown_path: str
    phase_count: int


class ContextSyncResult(BaseModel):
    """Result of syncing the managed goal block into AGENTS.md / CLAUDE.md."""

    model_config = ConfigDict(extra="forbid")

    created: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)


class SimulationScenarioResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    passed: bool
    summary: str
    checks: list[str] = Field(default_factory=list)
    friction: list[str] = Field(default_factory=list)


class SimulationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    summary: str
    scenarios: list[SimulationScenarioResult] = Field(default_factory=list)


class NativeGoalEmission(BaseModel):
    """A native stop-condition derived from the current phase's acceptance."""

    model_config = ConfigDict(extra="forbid")

    adapter: Literal["claude", "codex"]
    condition: str
    command: str
    notes: list[str] = Field(default_factory=list)
