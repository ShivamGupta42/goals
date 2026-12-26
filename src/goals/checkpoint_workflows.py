from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from goals.checkpoints import (
    COMPLETE_CHECKPOINT_STATUSES,
    USER_CHECKPOINT_KINDS,
    build_current_checkpoint_brief,
    checkpoint_is_asked,
    is_automatic_notice,
    is_future_phase,
    is_user_checkpoint,
    replies_since_asked,
    user_message_by_id,
)
from goals.models import (
    CheckpointKind,
    DesiredProperty,
    CheckpointStatus,
    CurrentCheckpointBrief,
    Event,
    EventType,
    GoalSnapshot,
    Phase,
    PhaseCheckpoint,
    utc_now,
)
from goals.gates import GATE_APPROVALS, auto_check_proves, unattended_run
from goals.runtime import active_goal_dir, append_event, load_active_snapshot
from goals.storage import EventStore, GoalsError


def current_checkpoint(cwd: Path) -> CurrentCheckpointBrief:
    return build_current_checkpoint_brief(load_active_snapshot(cwd))


def render_checkpoint_list(snapshot: GoalSnapshot) -> str:
    lines = ["# Phase Checkpoints", ""]
    found = False
    for phase in snapshot.phases:
        if not phase.checkpoints:
            continue
        found = True
        lines.append(f"## {phase.phase_id} - {phase.title}")
        for checkpoint in phase.checkpoints:
            required = "required" if checkpoint.required else "optional"
            user = " user" if checkpoint.needs_user else ""
            lines.append(
                f"- [{checkpoint.status}][{checkpoint.kind}][{required}{user}] "
                f"{checkpoint.checkpoint_id}: {checkpoint.title}"
            )
            if checkpoint.summary:
                lines.append(f"  Summary: {checkpoint.summary}")
            if checkpoint.evidence_refs:
                lines.append(f"  Evidence: {', '.join(checkpoint.evidence_refs)}")
            provenance = checkpoint_provenance(snapshot, checkpoint)
            if provenance:
                lines.append(f"  {provenance}")
    if not found:
        lines.append("- No checkpoints recorded.")
    return "\n".join(lines) + "\n"


def unverified_closes(phase: Phase) -> list[str]:
    """Lines for this phase's user checkpoints closed without a recorded reply."""
    return [
        f"Not verified: {c.title or c.checkpoint_id} was closed without a recorded reply "
        "from the user."
        for c in phase.checkpoints
        if c.unverified and c.status in COMPLETE_CHECKPOINT_STATUSES
    ]


def checkpoint_provenance(snapshot: GoalSnapshot, checkpoint: PhaseCheckpoint) -> str:
    """Plain-language line saying how a closed user checkpoint was closed."""
    if checkpoint.user_message_id:
        message = user_message_by_id(snapshot, checkpoint.user_message_id)
        if message is None:
            return f"Cites reply {checkpoint.user_message_id}, not found on this machine."
        if is_automatic_notice(message.text):
            return "Not verified: closed on an automatic notice, not a reply from the user."
        return f'Closed on the user\'s reply: "{_clip(message.text)}"'
    if checkpoint.unverified:
        return "Not verified: closed without a recorded reply from the user."
    return ""


def property_state(snapshot: GoalSnapshot, wanted: DesiredProperty) -> str:
    """Where a desired property's proof stands, in plain words addressed to the user."""
    phase = next((p for p in snapshot.phases if p.phase_id == wanted.phase_id), None)
    if phase is None:
        return f"meant for step {wanted.phase_id}, which this goal doesn't have"
    step = f"{phase.phase_id} ({phase.title})"
    if wanted.proof == "auto":
        verifications = phase.evidence.verifications if phase.evidence is not None else []
        proven = any(
            auto_check_proves(v, wanted.property_id, unattended_run()) for v in verifications
        )
        return (
            f"proven by an automated check in {step}"
            if proven
            else f"to be proven by an automated check in {step}"
        )
    check = next((c for c in phase.checkpoints if c.checkpoint_id == wanted.property_id), None)
    if check is None:
        return f"you'll confirm this in {step}"
    if check.unverified:
        return "closed without a reply from you on record (not verified)"
    if check.status in COMPLETE_CHECKPOINT_STATUSES:
        message = user_message_by_id(snapshot, check.user_message_id)
        if message is None:
            # Never claim the user's answer without their words on record (e.g.
            # closed by an older Goals, or a cited reply missing on this machine).
            return "closed with no reply from you on record"
        if is_automatic_notice(message.text):
            return "closed on an automatic notice, not a reply from you (not verified)"
        verb = "you said yes" if check.status == CheckpointStatus.PASSED else "you skipped this"
        return f'{verb}: "{_clip(message.text)}"'

    if checkpoint_is_asked(check):
        return "waiting on your answer"
    return f"you'll be asked in {step}, once there's something to try"


def confirmation_lines(snapshot: GoalSnapshot) -> list[str]:
    """One line per closed user checkpoint, and the reply (if any) it was closed on."""
    lines: list[str] = []
    superseded = {
        w.property_id for w in snapshot.desired_properties if w.status == "superseded"
    }
    property_checks = {w.property_id for w in snapshot.desired_properties}
    for phase in snapshot.phases:
        for checkpoint in phase.checkpoints:
            if checkpoint.status not in COMPLETE_CHECKPOINT_STATUSES:
                continue
            if (
                checkpoint.checkpoint_id in superseded
                and not checkpoint.user_message_id
                and not checkpoint.unverified
            ):
                continue  # set aside by a revision before anyone answered it
            provenance = checkpoint_provenance(snapshot, checkpoint)
            if not provenance and not (
                checkpoint.user_owned or checkpoint.kind in USER_CHECKPOINT_KINDS
            ):
                continue
            label = checkpoint.title or checkpoint.checkpoint_id
            # What was put to the user. A desired property's check already names
            # the want in its title (its summary is guidance for the agent).
            asked = "" if checkpoint.checkpoint_id in property_checks else (
                checkpoint.asked_summary or checkpoint.summary
            )
            about = f' — asked: "{_clip(asked)}"' if asked and asked != label else ""
            lines.append(
                f"{phase.phase_id} {label}{about} ({checkpoint.status}): "
                + (provenance or "no reply on record.")
            )
    return lines


def record_checkpoint(
    cwd: Path,
    phase_id: str,
    checkpoint_id: str,
    *,
    title: str = "",
    kind: CheckpointKind | None = None,
    status: CheckpointStatus | None = None,
    required: bool | None = None,
    needs_user: bool | None = None,
    summary: str = "",
    evidence_refs: list[str] | None = None,
    decision_refs: list[str] | None = None,
    notes: str = "",
    user_message_id: str | None = None,
    unverified: bool = False,
    confirm_person: Callable[[str], bool] | None = None,
) -> PhaseCheckpoint:
    """Record or update a checkpoint.

    ``None`` means "keep what's recorded" (or the default for a new checkpoint),
    so an update that omits an option can't quietly change it — e.g. close a
    checkpoint by defaulting ``status`` to passed, or drop ``needs_user``.
    """
    snapshot = load_active_snapshot(cwd)
    phase = _phase_or_error(snapshot, phase_id)
    existing = _checkpoint_or_none(phase, checkpoint_id)
    if kind is None:
        kind = existing.kind if existing else CheckpointKind.CUSTOM
    asked_status_given = status is not None
    if status is None:
        status = existing.status if existing else CheckpointStatus.PASSED
    if required is None:
        required = existing.required if existing else True
    closing = status in COMPLETE_CHECKPOINT_STATUSES
    if (
        existing is not None
        and is_user_checkpoint(existing)
        and existing.required
        and not required
        and not closing
    ):
        otherwise = (
            "" if replies_reach_goals(snapshot) else " (or --unverified, shown as not verified)"
        )
        raise GoalsError(
            f"{phase_id} checkpoint {checkpoint_id} is the user's to answer; it can't be made "
            f"optional. Waive it on their reply instead{otherwise}."
        )
    _refuse_early_property_check(snapshot, phase_id, checkpoint_id, asking=needs_user is True or status == CheckpointStatus.NEEDS_USER, closing=closing)
    explicitly_asked = status == CheckpointStatus.NEEDS_USER and asked_status_given
    if closing:
        needs_user = False
    elif status == CheckpointStatus.NEEDS_USER:
        needs_user = True
    elif needs_user is None:
        needs_user = existing.needs_user if existing else False
    user_owned = (
        (existing is not None and is_user_checkpoint(existing))
        or kind in USER_CHECKPOINT_KINDS
        or needs_user
    )
    cited, unverified = _closing_provenance(
        snapshot,
        phase_id,
        checkpoint_id,
        existing,
        user_owned=user_owned,
        closing=closing,
        user_message_id=user_message_id,
        unverified=unverified,
        session_on_record=lambda: _seen_by_a_host_session(cwd),
        confirm_person=confirm_person,
    )
    # Asking starts the reply window. An edit to an already-asked checkpoint keeps
    # it (so the user's answer still counts); an explicit --status needs_user
    # re-asks. The asking host session, when known, is the one whose replies count.
    now_asked = not closing and needs_user
    was_asked = existing is not None and checkpoint_is_asked(existing)
    resolved_summary = summary or (existing.summary if existing else "")
    if now_asked and (explicitly_asked or not was_asked):
        asked_summary = resolved_summary
    else:
        asked_summary = existing.asked_summary if existing is not None else ""
    if now_asked and (explicitly_asked or not was_asked):
        # Keep a known asking session when this shell can't tell us its own, so
        # re-asking from an unknown session never widens who can answer.
        asked_at = utc_now()
        asked_session = current_host_session() or (
            existing.asked_session if existing is not None and was_asked else ""
        )
    elif now_asked and existing is not None:
        asked_at, asked_session = existing.asked_at, existing.asked_session
    else:
        asked_at, asked_session = "", ""
    checkpoint = PhaseCheckpoint(
        checkpoint_id=checkpoint_id,
        kind=kind,
        title=title or (existing.title if existing else checkpoint_id),
        status=status,
        required=required,
        needs_user=needs_user,
        summary=summary or (existing.summary if existing else ""),
        evidence_refs=evidence_refs
        if evidence_refs is not None
        else (existing.evidence_refs if existing else []),
        decision_refs=decision_refs
        if decision_refs is not None
        else (existing.decision_refs if existing else []),
        created_at=existing.created_at if existing else utc_now(),
        updated_at=utc_now(),
        notes=notes or (existing.notes if existing else ""),
        user_message_id=cited,
        unverified=unverified,
        user_owned=user_owned,
        asked_at=asked_at,
        asked_session=asked_session,
        asked_summary=asked_summary,
    )
    _append_checkpoint(cwd, snapshot.goal_id, phase_id, checkpoint)
    return checkpoint


#: Env vars through which a host tells the agent's shell its session id. The
#: user-prompt hook receives the same id, so a reply can be tied to the session
#: that asked. Unknown host → no stamp → any reply after asking counts.
HOST_SESSION_ENV_VARS = ("CLAUDE_CODE_SESSION_ID",)
#: What Claude Code sets in its sessions' shells: the session's id and `CLAUDECODE`.
AGENT_SHELL_ENV = (*HOST_SESSION_ENV_VARS, "CLAUDECODE")


def current_host_session() -> str:
    for name in HOST_SESSION_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def replies_reach_goals(snapshot: GoalSnapshot) -> bool:
    """Whether the hook has already recorded a reply from this very session.

    ``--unverified`` is for a host that cannot record the answer. This session
    demonstrably can, so the flag would only let the agent answer for the user. Kept
    where that is not shown: a shell with no session id (a person's terminal, some
    hosts), and a session with no recorded reply of its own (perhaps no hook there).
    """
    here = current_host_session()
    return bool(here) and any(
        message.session_id == here and not is_automatic_notice(message.text)
        for message in snapshot.user_messages
    )


def waive_checkpoint(
    cwd: Path,
    phase_id: str,
    checkpoint_id: str,
    reason: str,
    *,
    user_message_id: str | None = None,
    unverified: bool = False,
) -> PhaseCheckpoint:
    snapshot = load_active_snapshot(cwd)
    phase = _phase_or_error(snapshot, phase_id)
    existing = _checkpoint_or_none(phase, checkpoint_id)
    if existing is None:
        raise GoalsError(f"Unknown checkpoint id for {phase_id}: {checkpoint_id}")
    user_owned = is_user_checkpoint(existing)
    _refuse_early_property_check(snapshot, phase_id, checkpoint_id, asking=False, closing=True)
    cited, unverified = _closing_provenance(
        snapshot,
        phase_id,
        checkpoint_id,
        existing,
        user_owned=user_owned,
        closing=True,
        user_message_id=user_message_id,
        unverified=unverified,
        session_on_record=lambda: _seen_by_a_host_session(cwd),
    )
    checkpoint = existing.model_copy(
        update={
            "status": CheckpointStatus.WAIVED,
            "needs_user": False,
            "summary": reason,
            "updated_at": utc_now(),
            "notes": reason,
            "user_message_id": cited,
            "unverified": unverified,
            "user_owned": user_owned,
        }
    )
    _append_checkpoint(cwd, snapshot.goal_id, phase_id, checkpoint)
    return checkpoint


def _refuse_early_property_check(
    snapshot: GoalSnapshot, phase_id: str, checkpoint_id: str, *, asking: bool, closing: bool
) -> None:
    """A desired property the user judges is asked in its own phase, not before.

    Asking during Discovery would let "yes, that's what I want" count as "yes, it
    feels right" before anything exists to try.
    """
    if not (asking or closing):
        return
    is_property_check = any(
        wanted.property_id == checkpoint_id and wanted.proof == "user" and wanted.status == "active"
        for wanted in snapshot.desired_properties
    )
    if is_property_check and is_future_phase(snapshot, phase_id):
        raise GoalsError(
            f"{checkpoint_id} is a desired property the user judges once there's something to "
            f"try; ask it when {phase_id} is the current phase (now {snapshot.current_phase})."
        )


def _closing_provenance(
    snapshot: GoalSnapshot,
    phase_id: str,
    checkpoint_id: str,
    existing: PhaseCheckpoint | None,
    *,
    user_owned: bool,
    closing: bool,
    user_message_id: str | None,
    unverified: bool,
    session_on_record: Callable[[], bool],
    confirm_person: Callable[[str], bool] | None = None,
) -> tuple[str, bool]:
    """Decide how a checkpoint may be closed; return (cited message id, unverified).

    A user-owned checkpoint can only be passed or waived with a reply the host
    recorded after it was asked (and not already used to close another
    checkpoint) — or an explicit ``unverified`` claim, shown as not verified.
    A checkpoint that was already a closed user checkpoint keeps its provenance;
    relabelling a closed agent checkpoint as a user one counts as a new closing.
    """
    if not closing or not user_owned:
        return "", False
    if (
        existing is not None
        and existing.status in COMPLETE_CHECKPOINT_STATUSES
        and is_user_checkpoint(existing)
    ):
        return existing.user_message_id, existing.unverified
    replies = replies_since_asked(snapshot, existing)
    if user_message_id:
        if not any(m.message_id == user_message_id for m in replies):
            raise GoalsError(
                f"{user_message_id} isn't an unused reply recorded after {phase_id} checkpoint "
                f"{checkpoint_id} was put to the user."
            )
        return user_message_id, False
    if replies:
        return replies[-1].message_id, False
    recorded_here = replies_reach_goals(snapshot)
    if unverified and not recorded_here and existing is not None and checkpoint_is_asked(existing):
        if checkpoint_id in GATE_APPROVALS:
            _require_a_person(phase_id, checkpoint_id, session_on_record(), confirm_person)
        return "", True  # asked, but this host can't record the answer: labelled
    if existing is None or not checkpoint_is_asked(existing):
        otherwise = (
            "."
            if recorded_here
            else " (on a host without the Goals hook, --unverified then closes it, shown "
            "as not verified)."
        )
        raise GoalsError(
            f"{phase_id} checkpoint {checkpoint_id} is the user's to answer and hasn't been "
            "put to them yet. Record it with --status needs_user and ask them; close it after "
            f"they reply{otherwise}"
        )
    here = current_host_session()
    if existing.asked_session and here and existing.asked_session != here:
        raise GoalsError(
            f"{phase_id} checkpoint {checkpoint_id} was asked in another session, and only "
            "replies typed there count. Re-ask it here with `--status needs_user`, ask the "
            "user, and close it after they answer."
        )
    otherwise = (
        "Goals has recorded their replies from this session, so --unverified is not accepted: "
        "ask, then end your turn."
        if recorded_here
        else "On a host without the Goals hook, pass --unverified (it will show as not verified)."
    )
    raise GoalsError(
        f"{phase_id} checkpoint {checkpoint_id} waits on the user, and no reply from them has "
        "been recorded since it was asked. Ask them and wait for their answer — Goals records "
        f"it when they reply. {otherwise}"
    )


def _require_a_person(
    phase_id: str,
    checkpoint_id: str,
    session_on_record: bool,
    confirm_person: Callable[[str], bool] | None,
) -> None:
    """The approvals that lift a rule fail closed. With no recorded reply, only a person who
    confirms at a terminal can give one, on a goal no agent session has touched."""
    label = (
        f"{phase_id} checkpoint {checkpoint_id} lifts a rule of this goal, so --unverified"
    )
    agent = [name for name in AGENT_SHELL_ENV if os.environ.get(name)]
    if agent or session_on_record:
        why = f"{agent[0]} is set" if agent else "an agent session is on this goal's record"
        raise GoalsError(
            f"{label} can't close it: {why}. It needs the user's reply: ask them, end your "
            "turn, and close it on the recorded reply."
        )
    question = f"{phase_id} {checkpoint_id}: do you approve this yourself?"
    if confirm_person is None or not confirm_person(question):
        raise GoalsError(f"{label} needs you to say yes at an interactive terminal.")


def _seen_by_a_host_session(cwd: Path) -> bool:
    """Whether a host session is on this goal's record: a reply it recorded, or a question
    asked from it. A closed checkpoint forgets who asked, so the log is read."""
    for event in EventStore(active_goal_dir(cwd)).read_events():
        if event.event_type == EventType.USER_MESSAGE_RECORDED:
            if (event.payload.get("message") or {}).get("session_id"):
                return True
        elif event.event_type == EventType.PHASE_CHECKPOINT_RECORDED:
            if (event.payload.get("checkpoint") or {}).get("asked_session"):
                return True
    return False


def _clip(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _append_checkpoint(cwd: Path, goal_id: str, phase_id: str, checkpoint: PhaseCheckpoint) -> None:
    append_event(
        cwd,
        Event(
            goal_id=goal_id,
            event_type=EventType.PHASE_CHECKPOINT_RECORDED,
            payload={"phase_id": phase_id, "checkpoint": checkpoint.model_dump()},
        ),
    )


def _phase_or_error(snapshot: GoalSnapshot, phase_id: str) -> Phase:
    for phase in snapshot.phases:
        if phase.phase_id == phase_id:
            return phase
    valid = ", ".join(p.phase_id for p in snapshot.phases) or "none"
    raise GoalsError(f"Unknown phase id: {phase_id}. Valid phases: {valid}.")


def _checkpoint_or_none(phase: Phase, checkpoint_id: str) -> PhaseCheckpoint | None:
    for checkpoint in phase.checkpoints:
        if checkpoint.checkpoint_id == checkpoint_id:
            return checkpoint
    return None
