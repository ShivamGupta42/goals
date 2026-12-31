from __future__ import annotations

import json
import os
import time
import types
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterator, Union, get_args, get_origin

from pydantic import BaseModel

from goals.checkpoints import asked_time, checkpoint_is_asked, phase_checkpoint_blockers

from goals.models import (
    Assumption,
    CheckpointKind,
    CheckpointStatus,
    Decision,
    DesiredProperty,
    DiscoveryRevision,
    Evidence,
    EvidenceArtifact,
    Event,
    EventType,
    GateResult,
    GateVerdict,
    GoalArchitectureMap,
    GoalBudget,
    GoalSnapshot,
    GoalStatus,
    JudgementRecord,
    PainPoint,
    PhaseCheckpoint,
    PhaseStatus,
    Precondition,
    PreconditionResult,
    ToolHealthCheck,
    ProblemBreakdown,
    RerunResult,
    SourceClaim,
    SourceRecord,
    UserMessage,
)


class GoalsError(RuntimeError):
    """Base error for user-facing Goals failures."""


#: Env vars through which a host tells the agent's shell its session id.
HOST_SESSION_ENV_VARS = ("CLAUDE_CODE_SESSION_ID",)
#: What marks an agent's shell: Claude Code's session id and `CLAUDECODE`, and the two
#: names a Codex shell sets (found in the Codex CLI 0.180 binary).
AGENT_SHELL_ENV = (*HOST_SESSION_ENV_VARS, "CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX")


def host_stamp() -> str:
    """The agent session this process runs in: its id, "agent" when only marked, or ""."""
    for name in HOST_SESSION_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return "agent" if any(os.environ.get(name) for name in AGENT_SHELL_ENV) else ""


_KNOWN_EVENT_TYPES = {member.value for member in EventType}


def _is_retired_event(line: str) -> bool:
    """True if a line is a well-formed event for a since-removed feature.

    Earlier versions recorded events (e.g. ``asset_recorded``) whose event_type
    is no longer a known member. They have no replay handler, so skipping them
    lets an upgraded Goals still load goals started on a previous version
    instead of bricking the whole goal. Genuinely corrupt lines are not retired.
    """
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    event_type = data.get("event_type")
    return isinstance(event_type, str) and event_type not in _KNOWN_EVENT_TYPES


def _drop_unknown_fields(payload: object, model: type) -> object:
    """Strip keys a model — and its declared nested models — no longer declares.

    Forward-compat load: lets an older binary read an event or snapshot a newer one
    wrote with fields this binary does not know, at the top level and inside nested
    models and lists of models. Non-model values pass through unchanged, so a genuine
    type mismatch still surfaces at ``model_validate`` rather than being masked.

    Termination is bounded by the payload, not the type graph: recursion only descends
    into strict child values of finite, acyclic JSON, so a self-referential *model*
    could not loop (that would require self-referential *data*, which JSON cannot
    express). No depth guard is needed.
    """
    if not isinstance(payload, dict):
        return payload
    fields = getattr(model, "model_fields", {})
    cleaned: dict = {}
    for key, value in payload.items():
        if key not in fields:
            continue
        cleaned[key] = _clean_nested(value, fields[key].annotation)
    return cleaned


def _clean_nested(value: object, annotation: object) -> object:
    """Recurse into a value when its field declares a model or list-of-models."""
    nested = _nested_model(annotation)
    if nested is None:
        return value
    kind, submodel = nested
    if kind == "single" and isinstance(value, dict):
        return _drop_unknown_fields(value, submodel)
    if kind == "list" and isinstance(value, list):
        return [
            _drop_unknown_fields(item, submodel) if isinstance(item, dict) else item
            for item in value
        ]
    return value


def _nested_model(annotation: object) -> tuple[str, type] | None:
    """Classify a field annotation for nested forward-compat stripping.

    Returns ``("single", Model)`` for ``Model`` / ``Optional[Model]``, ``("list", Model)``
    for ``list[Model]`` / ``Optional[list[Model]]``, else ``None``. Other shapes (dicts,
    unions of multiple models, scalars) are intentionally left untouched.
    """
    annotation = _unwrap_optional(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return ("single", annotation)
    if get_origin(annotation) is list:
        args = get_args(annotation)
        if len(args) == 1:
            item = _unwrap_optional(args[0])
            if isinstance(item, type) and issubclass(item, BaseModel):
                return ("list", item)
    return None


def _unwrap_optional(annotation: object) -> object:
    """Reduce ``X | None`` / ``Optional[X]`` to ``X`` (leave other unions alone)."""
    if get_origin(annotation) in (Union, types.UnionType):
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return annotation


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)  # a failed write leaves no stray temp file
        raise


@contextmanager
def lock_file(path: Path, timeout_seconds: float = 5.0) -> Iterator[None]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    guard_path = lock_path.with_suffix(lock_path.suffix + ".takeover")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            pid = _lock_pid(lock_path)
            if _lock_is_stale(lock_path) and _remove_stale_lock(lock_path, guard_path, pid):
                # The holder died without releasing it (killed hook, crash):
                # break it rather than wedging every later write to this goal.
                continue
            if time.monotonic() - start > timeout_seconds:
                message = f"Timed out waiting for lock: {lock_path}"
                if guard_path.exists():
                    message += (
                        ". A process may have stopped while taking this lock over. If no Goals "
                        f"command is running, remove {guard_path} by hand and try again."
                    )
                raise GoalsError(message) from None
            time.sleep(0.05)
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _remove_stale_lock(lock_path: Path, guard_path: Path, dead_pid: int | None) -> bool:
    """Remove the lock if it still names ``dead_pid``; True when it did.

    Every removal of a stale lock holds the guard file and reads the lock again
    under it. Otherwise a process that judged the lock stale a moment ago could
    remove the live lock of another that has taken it over since. A guard left by
    a process that died here is never broken automatically.
    """
    try:
        os.close(os.open(guard_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    try:
        if _lock_pid(lock_path) != dead_pid or not _lock_is_stale(lock_path):
            return False
        lock_path.unlink(missing_ok=True)
        return True
    finally:
        guard_path.unlink(missing_ok=True)


def _lock_pid(lock_path: Path) -> int | None:
    try:
        return int(lock_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _lock_is_stale(lock_path: Path) -> bool:
    """True when the lock names a process that no longer exists.

    A lock with no readable pid (written by an older Goals, or caught mid-write)
    is left alone and waited out as before. POSIX only: on Windows
    ``os.kill(pid, 0)`` would terminate the holder, not probe it.
    """
    if os.name != "posix":
        return False
    pid = _lock_pid(lock_path)
    if pid is None or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False  # alive, owned by another user
    return False


class EventStore:
    def __init__(self, goal_dir: Path):
        self.goal_dir = goal_dir
        self.events_path = goal_dir / "events.jsonl"
        self.snapshot_path = goal_dir / "goal.json"

    def read_events(self) -> list[Event]:
        if not self.events_path.exists():
            return []
        events: list[Event] = []
        # Split on "\n" only: str.splitlines() also splits on U+2028/U+2029/U+0085, which the
        # writer leaves unescaped inside a JSON string, and would cut one event in two.
        text = self.events_path.read_text(encoding="utf-8")
        for line_number, line in enumerate(text.split("\n"), start=1):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                events.append(Event.model_validate(_drop_unknown_fields(data, Event)))
            except Exception as exc:  # noqa: BLE001
                if _is_retired_event(line):
                    continue
                raise GoalsError(
                    f"Invalid event at {self.events_path}:{line_number}: {exc}"
                ) from exc
        return events

    def append(
        self, event: Event, *, guard: Callable[[list[Event]], None] | None = None
    ) -> None:
        """Add one event. ``guard`` is called with the log as it is, under the same lock as
        the write, and raises to refuse: what it checked still holds when the event lands."""
        with lock_file(self.events_path):
            events = self.read_events()
            if any(existing.event_id == event.event_id for existing in events):
                return
            if guard is not None:
                guard(events)
            if not event.host_session:
                event = event.model_copy(update={"host_session": host_stamp()})
            event = _with_causality(events, event)
            snapshot = derive_snapshot(events + [event])
            # Keep every existing line byte-for-byte. Re-serializing parsed events
            # would silently delete lines this version can't parse (event types or
            # fields from a newer Goals) and rewrite history on every append.
            existing = (
                self.events_path.read_text(encoding="utf-8") if self.events_path.exists() else ""
            )
            if existing and not existing.endswith("\n"):
                existing += "\n"
            atomic_write_text(self.events_path, existing + event.model_dump_json() + "\n")
            atomic_write_text(self.snapshot_path, snapshot.model_dump_json(indent=2) + "\n")

    def snapshot(self) -> GoalSnapshot:
        events = self.read_events()
        if not events:
            raise GoalsError("No events found for this goal.")
        return derive_snapshot(events)


def _results_by_id(results: list[dict]) -> dict[str, dict]:
    """One result per verification id; the first that did not pass wins.

    Older logs can hold several results under one id. Letting the last one win
    would show a failed check as passed.
    """
    by_id: dict[str, dict] = {}
    for item in results:
        kept = by_id.get(item["verification_id"])
        if kept is None or (kept.get("ran") and kept.get("passed")):
            by_id[item["verification_id"]] = item
    return by_id


def derive_snapshot(events: list[Event]) -> GoalSnapshot:
    if not events:
        raise GoalsError("Cannot derive a snapshot without events.")
    first = events[0]
    if first.event_type != EventType.GOAL_CREATED:
        raise GoalsError("First event must be goal_created.")
    snapshot = GoalSnapshot.model_validate(
        _drop_unknown_fields(first.payload["snapshot"], GoalSnapshot)
    )
    snapshot.event_count = len(events)
    seen_messages = {m.message_id for m in snapshot.user_messages}
    # (phase id, checkpoint id) -> user messages in the log when it was last asked.
    messages_before_ask: dict[tuple[str, str], int] = {}
    # Phases a Discovery revision reset that haven't passed review since. An
    # accept for one of them (e.g. from an older Goals that skipped the revision
    # and accepted on stale reviews) is ignored, as the accept command would
    # refuse it — so the revision can't be silently undone.
    unreviewed_since_revision: set[str] = set()
    for event in events[1:]:
        snapshot.last_updated = event.timestamp
        payload = event.payload
        if event.event_type == EventType.PHASE_STARTED:
            phase = _phase(snapshot, payload["phase_id"])
            phase.status = PhaseStatus.IN_PROGRESS
            snapshot.current_phase = phase.phase_id
            _mark_active_if_reopened(snapshot)
        elif event.event_type == EventType.PHASE_EVIDENCE:
            phase = _phase(snapshot, payload["phase_id"])
            evidence = Evidence.model_validate(
                _drop_unknown_fields(payload["evidence"], Evidence)
            )
            # Recorded evidence declares *what* will be verified; it can never assert
            # that a check passed. Strip any agent-set execution result so the only
            # path to ran/passed is the engine running it (PHASE_VERIFIED).
            for verification in evidence.verifications:
                verification.ran = False
                verification.passed = False
                verification.output_excerpt = ""
                verification.ran_at = ""
                verification.exit_code = None
                verification.output_sha256 = ""
                verification.input_sha256 = {}
                verification.rerun_failed = False
            evidence.artifacts = []
            phase.evidence = evidence
            phase.proof_revision = event.event_id
            phase.status = PhaseStatus.NEEDS_REVIEW
            snapshot.current_phase = phase.phase_id
            _mark_active_if_reopened(snapshot)
            # New evidence invalidates any prior review: a PASS must reflect the
            # *current* evidence, or re-recording evidence after a pass would let
            # `accept` ride a stale review without re-verifying.
            phase.reviews.clear()
        elif event.event_type == EventType.PHASE_VERIFIED:
            phase = _phase(snapshot, payload["phase_id"])
            if _proof_moved_on(phase, payload):
                continue  # evidence recorded while the checks ran: these results are not its
            if phase.evidence is not None:
                phase.proof_revision = event.event_id
                executed = _results_by_id(payload.get("verifications", []))
                for verification in phase.evidence.verifications:
                    result = executed.get(verification.verification_id)
                    if result is not None:
                        verification.ran = bool(result.get("ran"))
                        verification.passed = bool(result.get("passed"))
                        verification.output_excerpt = result.get("output_excerpt", "")
                        verification.ran_at = result.get("ran_at", "")
                        verification.exit_code = result.get("exit_code")
                        verification.output_sha256 = result.get("output_sha256", "")
                        verification.inputs = result.get("inputs", verification.inputs)
                        verification.input_sha256 = result.get("input_sha256", {})
                        # Set only in a result kept because the check was refused.
                        verification.rerun_failed = bool(result.get("rerun_failed"))
                phase.evidence.artifacts = [
                    EvidenceArtifact.model_validate(
                        _drop_unknown_fields(item, EvidenceArtifact)
                    )
                    for item in payload.get("artifacts", [])
                ]
                snapshot.current_phase = phase.phase_id
                _mark_active_if_reopened(snapshot)
                # Re-running checks changes the proof, so any prior review is stale.
                phase.reviews.clear()
        elif event.event_type == EventType.PHASE_REVIEWED:
            phase = _phase(snapshot, payload["phase_id"])
            # Drop GateResult keys this binary no longer declares — at the top level and
            # inside nested models — so an older binary can replay an event a newer one
            # wrote with an added field (e.g. `findings`, or a new field inside a finding).
            # Matches the snapshot-level forward-compat stance above.
            result = GateResult.model_validate(
                _drop_unknown_fields(payload["gate_result"], GateResult)
            )
            if result.verdict == GateVerdict.PASS and _proof_moved_on(
                phase, payload["gate_result"]
            ):
                continue  # it judged evidence that has since been replaced: not a pass
            phase.reviews.append(result)
            if phase.reviews[-1].verdict == GateVerdict.PASS and (
                phase is snapshot.phases[0] or not _revision_open(snapshot)
            ):
                # A later phase's pass only counts once the user has re-confirmed
                # the first phase against the new framing.
                unreviewed_since_revision.discard(phase.phase_id)
            snapshot.current_phase = phase.phase_id
            _mark_active_if_reopened(snapshot)
        elif event.event_type == EventType.PHASE_CHECKPOINT_RECORDED:
            phase = _phase(snapshot, payload["phase_id"])
            raw = payload["checkpoint"]
            checkpoint = PhaseCheckpoint.model_validate(_drop_unknown_fields(raw, PhaseCheckpoint))
            prior = next(
                (c for c in phase.checkpoints if c.checkpoint_id == checkpoint.checkpoint_id),
                None,
            )
            if (
                prior is None
                or not checkpoint_is_asked(prior)
                or asked_time(prior) != asked_time(checkpoint)
            ):  # not just an edit of a question already put to the user
                messages_before_ask[phase.phase_id, checkpoint.checkpoint_id] = len(
                    snapshot.user_messages
                )
            if isinstance(raw, dict) and "user_owned" not in raw:
                # Written by an older Goals that doesn't know ownership (and
                # defaulted --kind to custom): a user checkpoint stays the user's.
                if prior is not None and prior.user_owned:
                    checkpoint.user_owned = True
                    if checkpoint.kind == CheckpointKind.CUSTOM:
                        checkpoint.kind = prior.kind
            if checkpoint.user_message_id and checkpoint.user_message_id not in snapshot.cited_message_ids:
                snapshot.cited_message_ids.append(checkpoint.user_message_id)
            _upsert_checkpoint(phase.checkpoints, checkpoint)
        elif event.event_type == EventType.PHASE_ACCEPTED:
            phase = _phase(snapshot, payload["phase_id"])
            first = snapshot.phases[0]
            if phase.phase_id in unreviewed_since_revision or _proof_moved_on(phase, payload):
                continue
            if _revision_open(snapshot):
                if phase is not first or phase_checkpoint_blockers(first):
                    continue  # the accept command would refuse this; so does replay
                snapshot.discovery_revisions[-1].settled = True
            phase.status = PhaseStatus.ACCEPTED
            snapshot.current_phase = _next_pending_phase_id(snapshot)
            if snapshot.current_phase is None:
                snapshot.status = GoalStatus.COMPLETE
            elif snapshot.status == GoalStatus.COMPLETE:
                snapshot.status = GoalStatus.ACTIVE
        elif event.event_type == EventType.DECISION_REQUESTED:
            decision = Decision.model_validate(_drop_unknown_fields(payload["decision"], Decision))
            snapshot.decisions.append(decision)
            if payload["decision"].get("priority") == "blocking":
                snapshot.status = GoalStatus.BLOCKED
        elif event.event_type == EventType.DECISION_RECORDED:
            snapshot.judgements.append(
                JudgementRecord.model_validate(
                    _drop_unknown_fields(payload["judgement"], JudgementRecord)
                )
            )
        elif event.event_type == EventType.ASSUMPTION_RECORDED:
            assumption = Assumption.model_validate(
                _drop_unknown_fields(payload["assumption"], Assumption)
            )
            _upsert_assumption(snapshot.assumptions, assumption)
        elif event.event_type == EventType.BREAKDOWN_RECORDED:
            breakdown = ProblemBreakdown.model_validate(
                _drop_unknown_fields(payload["breakdown"], ProblemBreakdown)
            )
            _upsert_breakdown(snapshot.breakdowns, breakdown)
        elif event.event_type == EventType.USER_MESSAGE_RECORDED:
            message = UserMessage.model_validate(
                _drop_unknown_fields(payload["message"], UserMessage)
            )
            if message.message_id not in seen_messages:
                seen_messages.add(message.message_id)
                snapshot.user_messages.append(message)
        elif event.event_type == EventType.PAIN_POINT_RECORDED:
            pain = PainPoint.model_validate(_drop_unknown_fields(payload["pain_point"], PainPoint))
            _upsert_by(snapshot.pain_points, pain, "pain_id")
        elif event.event_type == EventType.DESIRED_PROPERTY_RECORDED:
            wanted = DesiredProperty.model_validate(
                _drop_unknown_fields(payload["property"], DesiredProperty)
            )
            _upsert_by(snapshot.desired_properties, wanted, "property_id")
        elif event.event_type == EventType.DISCOVERY_REVISED:
            revision = DiscoveryRevision.model_validate(
                _drop_unknown_fields(payload["revision"], DiscoveryRevision)
            )
            revision.settled = False
            revision.earlier_breakdowns = [b.breakdown_id for b in snapshot.breakdowns]
            _apply_discovery_revision(snapshot, revision)
            unreviewed_since_revision = {phase.phase_id for phase in snapshot.phases}
        elif event.event_type == EventType.ARCHITECTURE_UPDATED:
            snapshot.architecture = GoalArchitectureMap.model_validate(
                _drop_unknown_fields(payload["architecture"], GoalArchitectureMap)
            )
        elif event.event_type == EventType.SOURCE_RECORDED:
            source = SourceRecord.model_validate(
                _drop_unknown_fields(payload["source"], SourceRecord)
            )
            if not any(existing.source_id == source.source_id for existing in snapshot.sources):
                snapshot.sources.append(source)
            for claim_payload in payload.get("claims", []):
                claim = SourceClaim.model_validate(
                    _drop_unknown_fields(claim_payload, SourceClaim)
                )
                if not any(existing.claim == claim.claim for existing in snapshot.source_claims):
                    snapshot.source_claims.append(claim)
        elif event.event_type == EventType.GOAL_KIND_RECORDED:
            snapshot.kind = payload["kind"]
            snapshot.kind_recorded = True
        elif event.event_type == EventType.DECISION_AT_STAKE_RECORDED:
            snapshot.decision_at_stake = payload["decision"]
        elif event.event_type == EventType.BUDGET_RECORDED:
            snapshot.budget = GoalBudget.model_validate(
                _drop_unknown_fields(payload["budget"], GoalBudget)
            )
        elif event.event_type == EventType.PRECONDITION_RECORDED:
            precondition = Precondition.model_validate(
                _drop_unknown_fields(payload["precondition"], Precondition)
            )
            _upsert_by(snapshot.preconditions, precondition, "precondition_id")
        elif event.event_type == EventType.PRECONDITIONS_CHECKED:
            _phase(snapshot, payload["phase_id"]).precondition_results = [
                PreconditionResult.model_validate(
                    _drop_unknown_fields(item, PreconditionResult)
                )
                for item in payload["results"]
            ]
        elif event.event_type == EventType.CHECKS_RERUN:
            _apply_rerun(snapshot, event)
        elif event.event_type == EventType.LEARNING_CAPTURED:
            snapshot.learnings.append(payload["learning"])
        elif event.event_type == EventType.TOOL_HEALTH_RECORDED:
            snapshot.tool_health = [
                ToolHealthCheck.model_validate(item)
                for item in payload.get("checks", [])
            ]
    result = GoalSnapshot.model_validate(snapshot.model_dump())
    for phase in result.phases:  # after the copy above, which drops what is never saved
        for checkpoint in phase.checkpoints:
            checkpoint.messages_before_ask = messages_before_ask.get(
                (phase.phase_id, checkpoint.checkpoint_id), 0
            )
    return result


def _apply_rerun(snapshot: GoalSnapshot, event: Event) -> None:
    """A check that fails when run again takes its phase's proof with it.

    A pass changes nothing. A failure marks the check, so the phase is no longer accepted
    and no earlier review of it counts; only verifying it again clears the mark.
    """
    ran_against = {phase.phase_id: phase.proof_revision for phase in snapshot.phases}
    for item in event.payload.get("results", []):
        result = RerunResult.model_validate(_drop_unknown_fields(item, RerunResult))
        if result.passed:
            continue
        phase = _phase(snapshot, result.phase_id)
        if phase.evidence is None or (
            result.proof_revision and result.proof_revision != ran_against[phase.phase_id]
        ):
            continue  # evidence recorded while the checks ran: this result is not its
        for verification in phase.evidence.verifications:
            if verification.verification_id != result.verification_id:
                continue
            verification.passed = False
            verification.rerun_failed = True
            verification.exit_code = result.exit_code
            verification.output_sha256 = result.output_sha256
            verification.output_excerpt = ""
            phase.proof_revision = event.event_id
            phase.reviews.clear()
            if phase.status == PhaseStatus.ACCEPTED:
                phase.status = PhaseStatus.NEEDS_REVIEW
                _mark_active_if_reopened(snapshot)
                snapshot.current_phase = _next_pending_phase_id(snapshot)


def _proof_moved_on(phase, written: dict) -> bool:
    """True when ``written`` was worked out from evidence the phase no longer has.

    A record from a Goals that did not say which evidence it used is taken as it is.
    """
    used = written.get("proof_revision")
    return bool(used) and used != phase.proof_revision


def _phase(snapshot: GoalSnapshot, phase_id: str):
    for phase in snapshot.phases:
        if phase.phase_id == phase_id:
            return phase
    raise GoalsError(f"Unknown phase id: {phase_id}")


def _mark_active_if_reopened(snapshot: GoalSnapshot) -> None:
    if snapshot.status == GoalStatus.COMPLETE:
        snapshot.status = GoalStatus.ACTIVE


def _with_causality(events: list[Event], event: Event) -> Event:
    """Fill Trust V1 causal metadata for a newly appended event.

    Call sites can still construct plain events. The store owns the durable log,
    so it is the safest place to attach consistent trace and cause defaults.
    """
    trace_id = event.trace_id or _trace_id(events, event)
    caused_by = event.caused_by
    if caused_by is None and event.event_type != EventType.GOAL_CREATED:
        caused_by = _infer_cause(events, event)
    return event.model_copy(update={"trace_id": trace_id, "caused_by": caused_by})


def _trace_id(events: list[Event], event: Event) -> str:
    for existing in events:
        if existing.trace_id:
            return existing.trace_id
    return event.goal_id


def _infer_cause(events: list[Event], event: Event) -> str | None:
    phase_id = event.payload.get("phase_id")
    if isinstance(phase_id, str):
        if event.event_type == EventType.PHASE_VERIFIED:
            cause = _latest_event_id(events, EventType.PHASE_EVIDENCE, phase_id)
            if cause:
                return cause
        if event.event_type == EventType.PHASE_REVIEWED:
            cause = _latest_event_id(events, EventType.PHASE_VERIFIED, phase_id) or _latest_event_id(
                events, EventType.PHASE_EVIDENCE, phase_id
            )
            if cause:
                return cause
        if event.event_type == EventType.PHASE_ACCEPTED:
            cause = _latest_event_id(events, EventType.PHASE_REVIEWED, phase_id)
            if cause:
                return cause
        if event.event_type == EventType.PHASE_EVIDENCE:
            cause = _latest_event_id(events, EventType.PHASE_STARTED, phase_id)
            if cause:
                return cause
        if event.event_type == EventType.PHASE_CHECKPOINT_RECORDED:
            return _latest_phase_event_id(events, phase_id)
    if event.event_type == EventType.DECISION_RECORDED:
        cause = _latest_event_id(events, EventType.DECISION_REQUESTED)
        if cause:
            return cause
    return events[-1].event_id if events else None


def _latest_event_id(
    events: list[Event], event_type: EventType, phase_id: str | None = None
) -> str | None:
    for existing in reversed(events):
        if existing.event_type != event_type:
            continue
        if phase_id is not None and existing.payload.get("phase_id") != phase_id:
            continue
        return existing.event_id
    return None


def _latest_phase_event_id(events: list[Event], phase_id: str) -> str | None:
    for existing in reversed(events):
        if existing.payload.get("phase_id") == phase_id:
            return existing.event_id
    return events[-1].event_id if events else None


def _upsert_checkpoint(checkpoints: list[PhaseCheckpoint], checkpoint: PhaseCheckpoint) -> None:
    for index, existing in enumerate(checkpoints):
        if existing.checkpoint_id == checkpoint.checkpoint_id:
            checkpoints[index] = checkpoint
            return
    checkpoints.append(checkpoint)


def _upsert_by(items: list, item: BaseModel, key: str) -> None:
    """Replace the record with the same id (a later event updates it), else append."""
    for index, existing in enumerate(items):
        if getattr(existing, key) == getattr(item, key):
            items[index] = item
            return
    items.append(item)


def _upsert_assumption(assumptions: list[Assumption], assumption: Assumption) -> None:
    # Re-emitting an assumption (e.g. flipping status holding -> broken) replaces
    # the prior record rather than stacking a duplicate.
    for index, existing in enumerate(assumptions):
        if existing.assumption_id == assumption.assumption_id:
            assumptions[index] = assumption
            return
    assumptions.append(assumption)


def _upsert_breakdown(breakdowns: list[ProblemBreakdown], breakdown: ProblemBreakdown) -> None:
    for index, existing in enumerate(breakdowns):
        if existing.breakdown_id == breakdown.breakdown_id:
            breakdowns[index] = breakdown
            return
    breakdowns.append(breakdown)


def _revision_open(snapshot: GoalSnapshot) -> bool:
    """A Discovery revision the user hasn't re-confirmed the first phase for yet."""
    return bool(snapshot.discovery_revisions) and not snapshot.discovery_revisions[-1].settled


def _apply_discovery_revision(snapshot: GoalSnapshot, revision: DiscoveryRevision) -> None:
    """Start Discovery over without losing history.

    - Recorded pain points and desired properties are superseded (they stop
      gating); an open user check for a superseded property is waived.
    - The first phase reopens with its reviews cleared, and its understanding
      checkpoints go back to pending: the user must confirm the new framing.
    - Later phases lose their reviews; accepted ones go back to needs_review, so
      nothing stays "done" against the old framing.
    """
    snapshot.discovery_revisions.append(revision)
    superseded: set[str] = set()
    for pain in snapshot.pain_points:
        pain.status = "superseded"
    for wanted in snapshot.desired_properties:
        if wanted.status == "active" and wanted.proof == "user":
            superseded.add(wanted.property_id)
        wanted.status = "superseded"
    note = f"Superseded by a Discovery revision: {revision.reason}"
    for index, phase in enumerate(snapshot.phases):
        for checkpoint in phase.checkpoints:
            if checkpoint.status in {CheckpointStatus.PASSED, CheckpointStatus.WAIVED}:
                if index == 0 and checkpoint.kind == CheckpointKind.UNDERSTANDING:
                    _reset_understanding(checkpoint, revision)
                continue
            if checkpoint.checkpoint_id in superseded:
                checkpoint.status = CheckpointStatus.WAIVED
                checkpoint.needs_user = False
                checkpoint.summary = note
                checkpoint.notes = note
                checkpoint.updated_at = revision.revised_at
            elif index == 0 and checkpoint.kind == CheckpointKind.UNDERSTANDING:
                _reset_understanding(checkpoint, revision)
        phase.reviews = []
        if index == 0:
            phase.status = PhaseStatus.IN_PROGRESS
        elif phase.status == PhaseStatus.ACCEPTED:
            phase.status = PhaseStatus.NEEDS_REVIEW
    if snapshot.phases and not any(
        c.kind == CheckpointKind.UNDERSTANDING for c in snapshot.phases[0].checkpoints
    ):
        # Discovery was skipped before: the new framing still needs the user's yes.
        existing_ids = {c.checkpoint_id for c in snapshot.phases[0].checkpoints}
        snapshot.phases[0].checkpoints.append(
            PhaseCheckpoint(
                checkpoint_id="alignment" if "alignment" not in existing_ids else "alignment-revised",
                kind=CheckpointKind.UNDERSTANDING,
                title="Does this still match what you want to build?",
                status=CheckpointStatus.PENDING,
                required=True,
                user_owned=True,
                summary=f"Confirm with the user after the revision: {revision.reason}",
                created_at=revision.revised_at,
                updated_at=revision.revised_at,
            )
        )
    snapshot.current_phase = _next_pending_phase_id(snapshot)
    if snapshot.status == GoalStatus.COMPLETE:
        snapshot.status = GoalStatus.ACTIVE


def _reset_understanding(checkpoint: PhaseCheckpoint, revision: DiscoveryRevision) -> None:
    checkpoint.status = CheckpointStatus.PENDING
    checkpoint.needs_user = False
    checkpoint.user_message_id = ""
    checkpoint.unverified = False
    checkpoint.reply_not_found = False
    checkpoint.asked_at = ""
    checkpoint.asked_session = ""
    checkpoint.asked_summary = ""
    checkpoint.summary = f"Re-confirm with the user after the revision: {revision.reason}"
    checkpoint.updated_at = revision.revised_at


def _next_pending_phase_id(snapshot: GoalSnapshot) -> str | None:
    for phase in snapshot.phases:
        if phase.status != PhaseStatus.ACCEPTED:
            return phase.phase_id
    return None
