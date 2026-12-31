from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from goals.checkpoints import (
    COMPLETE_CHECKPOINT_STATUSES,
    USER_CHECKPOINT_KINDS,
    asked_time,
    asks_the_user,
    build_current_checkpoint_brief,
    checkpoint_is_asked,
    is_automatic_notice,
    is_future_phase,
    is_user_checkpoint,
    replies_since_asked,
    times_used_since_asked,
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
    UserMessage,
    utc_now,
)
from goals.gates import (
    GATE_APPROVALS,
    NOT_RECHECKED_CHECKPOINT,
    TERMINAL_CONFIRMATION,
    SkippedCheck,
    _shown,
    auto_check_proves,
    check_names,
    not_rechecked_phase_id,
    unattended_run,
)
from goals.proof_inputs import text_sha256
from goals.reply_transcript import look_for_reply
from goals.runtime import (
    active_goal_dir,
    append_event,
    load_active_snapshot,
    unrechecked_by_question,
)
from goals.storage import (
    AGENT_SHELL_ENV,
    HOST_SESSION_ENV_VARS,
    EventStore,
    GoalsError,
    derive_snapshot,
)


#: Said wherever a reply that `reply_not_found` marks is shown.
NOT_FOUND_MARK = " (Goals could not find it in Claude Code's record)"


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


def unverified_closes(phase: Phase, *, approvals_only: bool = False) -> list[str]:
    """Lines for this phase's user checkpoints closed without a recorded reply.

    With ``approvals_only``, just those that lifted a rule: they are said everywhere.
    """
    lines = []
    for c in phase.checkpoints:
        if not (c.unverified and c.status in COMPLETE_CHECKPOINT_STATUSES):
            continue
        name = c.title or c.checkpoint_id
        if c.checkpoint_id in GATE_APPROVALS:
            lines.append(f"{name}: {TERMINAL_CONFIRMATION}.")
        elif not approvals_only:
            lines.append(f"Not verified: {name} was closed without a recorded reply from the user.")
    return lines


def checkpoint_provenance(snapshot: GoalSnapshot, checkpoint: PhaseCheckpoint) -> str:
    """Plain-language line saying how a closed user checkpoint was closed."""
    if checkpoint.user_message_id:
        message = user_message_by_id(snapshot, checkpoint.user_message_id)
        if message is None:
            return f"Cites reply {checkpoint.user_message_id}, not found on this machine."
        if is_automatic_notice(message.text):
            return "Not verified: closed on an automatic notice, not a reply from the user."
        return f'Closed on the user\'s reply: "{_clip(message.text)}"{_mark(checkpoint)}'
    if checkpoint.unverified:
        if checkpoint.checkpoint_id in GATE_APPROVALS:
            return f"Closed, {TERMINAL_CONFIRMATION}."
        return "Not verified: closed without a recorded reply from the user."
    return ""


def _mark(checkpoint: PhaseCheckpoint) -> str:
    return NOT_FOUND_MARK if checkpoint.reply_not_found else ""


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
        return f'{verb}: "{_clip(message.text)}"{_mark(check)}'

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
    cited, unverified, not_found, guard = _closing_provenance(
        cwd,
        snapshot,
        phase_id,
        checkpoint_id,
        existing,
        user_owned=user_owned,
        closing=closing,
        user_message_id=user_message_id,
        unverified=unverified,
        confirm_person=confirm_person,
    )
    # Asking starts the reply window. An edit to an already-asked checkpoint keeps
    # it (so the user's answer still counts); an explicit --status needs_user
    # re-asks. The asking host session, when known, is the one whose replies count.
    now_asked = asks_the_user(status, needs_user)
    was_asked = existing is not None and checkpoint_is_asked(existing)
    resolved_summary = summary or (existing.summary if existing else "")
    if now_asked and (explicitly_asked or not was_asked):
        asked_summary = resolved_summary
    else:
        asked_summary = existing.asked_summary if existing is not None else ""
    if now_asked and (explicitly_asked or not was_asked):
        # Keep a known asking session when this shell can't tell us its own, so
        # re-asking from an unknown session never widens who can answer. A question put
        # to the user is recorded as needs_user, whatever status was asked for.
        status = CheckpointStatus.NEEDS_USER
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
        reply_not_found=not_found,
        user_owned=user_owned,
        asked_at=asked_at,
        asked_session=asked_session,
        asked_summary=asked_summary,
    )
    _append_checkpoint(cwd, snapshot.goal_id, phase_id, checkpoint, guard)
    return checkpoint




#: A check of the log made under its lock just before an event is written; raises to refuse.
_Guard = Callable[[list[Event]], None]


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
    cited, unverified, not_found, guard = _closing_provenance(
        cwd,
        snapshot,
        phase_id,
        checkpoint_id,
        existing,
        user_owned=user_owned,
        closing=True,
        user_message_id=user_message_id,
        unverified=unverified,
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
            "reply_not_found": not_found,
            "user_owned": user_owned,
            # A closed question is no longer asked, as record_checkpoint has it on a close.
            "asked_at": "",
            "asked_session": "",
        }
    )
    _append_checkpoint(cwd, snapshot.goal_id, phase_id, checkpoint, guard)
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
    cwd: Path,
    snapshot: GoalSnapshot,
    phase_id: str,
    checkpoint_id: str,
    existing: PhaseCheckpoint | None,
    *,
    user_owned: bool,
    closing: bool,
    user_message_id: str | None,
    unverified: bool,
    confirm_person: Callable[[str], bool] | None = None,
) -> tuple[str, bool, bool, _Guard | None]:
    """Decide how a checkpoint may be closed; return (cited message id, unverified, whether
    the reply could not be looked up, what must still hold when the close is written).

    A user-owned checkpoint can only be passed or waived with a reply the host
    recorded after it was asked (and not already used to close another
    checkpoint) — or an explicit ``unverified`` claim, shown as not verified. A
    reply that Claude Code's own transcript contradicts closes nothing.
    A checkpoint that was already a closed user checkpoint keeps its provenance;
    relabelling a closed agent checkpoint as a user one counts as a new closing.
    """
    if not closing or not user_owned:
        return "", False, False, None
    if (
        existing is not None
        and existing.status in COMPLETE_CHECKPOINT_STATUSES
        and is_user_checkpoint(existing)
    ):
        return existing.user_message_id, existing.unverified, existing.reply_not_found, None
    replies = replies_since_asked(snapshot, existing)
    answers = [m.message_id for m in replies]
    if user_message_id:
        replies = [m for m in replies if m.message_id == user_message_id]
        if not replies:
            raise GoalsError(
                f"{user_message_id} isn't an unused reply recorded after {phase_id} checkpoint "
                f"{checkpoint_id} was put to the user."
            )
    if replies and existing is not None:
        reply = replies[-1]
        unchanged = _unchanged(phase_id, existing, answers)
        used = times_used_since_asked(snapshot, existing, reply)
        not_found = _reply_not_found(cwd, phase_id, existing, reply, used, unchanged)
        return reply.message_id, False, not_found, unchanged
    recorded_here = replies_reach_goals(snapshot)
    if unverified and not recorded_here and existing is not None and checkpoint_is_asked(existing):
        guard = None
        if checkpoint_id in GATE_APPROVALS:
            guard = _confirm_at_terminal(cwd, phase_id, existing, confirm_person)
        return "", True, False, guard  # asked, but this host can't record the answer: labelled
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


def _unchanged(phase_id: str, asked: PhaseCheckpoint, answers: list[str]) -> _Guard:
    """What must still hold after a reply was looked up, which can take seconds: the question
    stands as it was put, and has the same replies."""

    def check(events: list[Event]) -> None:
        snapshot = derive_snapshot(events)
        now = _checkpoint_or_none(_phase_or_error(snapshot, phase_id), asked.checkpoint_id)
        if now != asked or [m.message_id for m in replies_since_asked(snapshot, now)] != answers:
            raise GoalsError(
                f"{phase_id} checkpoint {asked.checkpoint_id} changed, or got another reply, "
                "while Goals looked up the first one. Nothing was recorded: run the command again."
            )

    return check


def _reply_not_found(
    cwd: Path,
    phase_id: str,
    asked: PhaseCheckpoint,
    reply: UserMessage,
    used: int,
    unchanged: _Guard,
) -> bool:
    """Whether to mark a close on ``reply``: Goals could not look it up in the transcript of
    its session, on a goal a Claude Code session is on record for.

    Raises when the transcript contradicts the reply, and first puts the question to the user
    again, so the refused reply stops counting everywhere (``replies_since_asked``). Raises
    too, and changes nothing, where an approval that lifts a rule would get the mark.
    """
    name = asked.checkpoint_id
    seen = look_for_reply(
        reply.session_id, reply.text, asked_time(asked), reply.recorded_at, used=used
    )
    if seen == "found":
        return False
    if seen == "cannot_tell":
        marked = bool(asked.asked_session) or _claude_session_on_record(cwd)
        if marked and name in GATE_APPROVALS:
            raise GoalsError(
                f"{phase_id} checkpoint {name} was not closed: it lifts a rule of this goal, and "
                f'Goals could not confirm the reply "{_clip(reply.text)}" in Claude Code\'s record '
                "of the session. The question stays open. A Claude Code session worked on this goal, "
                "so this answer must be typed in Claude Code, not in Codex or another program, in a "
                "session that it saves (not with --no-session-persistence, and with "
                "CLAUDE_CONFIG_DIR as that session has it). Ask the question again there, then end "
                "your turn."
            )
        return marked
    # Asking again would also set aside a real reply that came in during the look.
    unchanged(EventStore(active_goal_dir(cwd)).read_events())
    record_checkpoint(
        cwd, phase_id, name, status=CheckpointStatus.NEEDS_USER, summary=asked.asked_summary
    )
    way_out = (
        "It lifts a rule of this goal, so --unverified is not accepted: only a reply the Goals "
        "hook records closes it."
        if name in GATE_APPROVALS
        else "If their real reply is refused, they can close it themselves in a terminal outside "
        f"the agent, shown as not verified: `goals checkpoint record {phase_id} {name} --status "
        "passed --unverified`."
    )
    raise GoalsError(
        f"{phase_id} checkpoint {name} was not closed: Claude Code's record of this session does "
        f'not hold the reply "{_clip(reply.text)}" since the question was asked, so it does not '
        "count as the user's words. The question is open again: ask the user to answer again, "
        f"then end your turn. {way_out}"
    )


def _claude_session_on_record(cwd: Path) -> bool:
    """Whether a Claude Code session wrote to this goal (`host_stamp`: other agents are only
    "agent"). A reply's own session id does not show it: a Codex hook sends one too."""
    events = EventStore(active_goal_dir(cwd)).read_events()
    return any(event.host_session not in ("", "agent") for event in events)


def _confirm_at_terminal(
    cwd: Path,
    phase_id: str,
    asked: PhaseCheckpoint,
    confirm_person: Callable[[str], bool] | None,
) -> _Guard:
    """A yes typed at a terminal, for an approval that lifts a rule; returns what must still
    hold when it is written.

    It is an accident guard, not proof of a person: a process can fake a terminal. So it is
    refused on any goal an agent session has touched, and recorded as not verified.
    """
    name = f"{_shown(phase_id)} checkpoint {_shown(asked.checkpoint_id)}"
    label = f"{name} lifts a rule of this goal, so --unverified"

    def refuse_under_an_agent(events: list[Event]) -> None:
        marks = [name for name in AGENT_SHELL_ENV if os.environ.get(name)]
        if marks or _host_session_on_record(events):
            why = f"{marks[0]} is set" if marks else "an agent session is on this goal's record"
            raise GoalsError(
                f"{label} can't close it: {why}. It needs the user's reply as the Goals hook "
                "records it: ask them, end your turn, and close it on that reply."
            )

    def still_as_asked(events: list[Event]) -> None:
        refuse_under_an_agent(events)
        phase = _phase_or_error(derive_snapshot(events), phase_id)
        now = _checkpoint_or_none(phase, asked.checkpoint_id)
        if now is None or not checkpoint_is_asked(now) or now != asked:
            raise GoalsError(
                f"{name} changed while you were being asked, so your yes was not recorded. "
                "Read it again and answer."
            )

    events = EventStore(active_goal_dir(cwd)).read_events()
    refuse_under_an_agent(events)
    if confirm_person is None or not confirm_person(_question(events, phase_id, asked)):
        raise GoalsError(f"{label} needs a yes typed at an interactive terminal.")
    return still_as_asked


def _left_out_when_asked(
    events: list[Event], phase_id: str, asked: PhaseCheckpoint
) -> list[SkippedCheck]:
    """The checks the latest rerun had left out when this question was put to the user."""
    return sorted(unrechecked_by_question(events, phase_id).get(asked.asked_at, set()))


def not_rechecked_note(events: list[Event], snapshot: GoalSnapshot) -> str:
    """The checks a waiting not-rechecked question is about, by name, or "" without one.

    Built where the question is shown and never stored with it: a question can be asked
    again in its recorded words (the undo of a run), which would then hold the list twice.
    """
    if not snapshot.phases:
        return ""
    phase = _phase_or_error(snapshot, not_rechecked_phase_id(snapshot))
    asked = _checkpoint_or_none(phase, NOT_RECHECKED_CHECKPOINT)
    if asked is None or not checkpoint_is_asked(asked):
        return ""
    skipped = _left_out_when_asked(events, phase.phase_id, asked)
    if not skipped:
        return ""
    names = check_names([(_shown(c.phase_id), _shown(c.verification_id)) for c in skipped])
    return (
        f"{_shown(phase.phase_id)} {NOT_RECHECKED_CHECKPOINT} question: the goal would finish "
        f"without running these checks again: {names}."
    )


def _question(events: list[Event], phase_id: str, asked: PhaseCheckpoint) -> str:
    """What the person is shown: the question as it was put, and exactly what it lifts."""
    lines = [
        f"{_shown(phase_id)} checkpoint {_shown(asked.checkpoint_id)}: {_shown(asked.title)}",
        *([f"Asked: {_shown(asked.asked_summary)}"] if asked.asked_summary else []),
    ]
    if asked.checkpoint_id == NOT_RECHECKED_CHECKPOINT:
        commands = {
            (phase.phase_id, v.verification_id): v.command
            for phase in derive_snapshot(events).phases
            if phase.evidence is not None
            for v in phase.evidence.verifications
        }
        lines.append("The goal would finish without running these checks again:")
        skipped = _left_out_when_asked(events, phase_id, asked)
        for check in skipped:
            command = commands.get((check.phase_id, check.verification_id), "")
            if text_sha256(command) != check.command_sha256:
                command = "(its command has changed since)"
            where = f"{_shown(check.phase_id)}/{_shown(check.verification_id)}"
            lines.append(f"  {where}: {_shown(command)}")
        if not skipped:
            lines.append("  none on record")
    else:
        lines.append(
            "It turns this research goal into a build goal: the answer would no longer have "
            "to name the decision it supports."
        )
    lines.append("Do you approve this yourself?")
    return "\n".join(lines)


def _host_session_on_record(events: list[Event]) -> bool:
    """Whether any agent session ever wrote to this goal, asked from it or sent a reply."""
    for event in events:
        if event.host_session:
            return True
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


def _append_checkpoint(
    cwd: Path,
    goal_id: str,
    phase_id: str,
    checkpoint: PhaseCheckpoint,
    guard: _Guard | None = None,
) -> None:
    append_event(
        cwd,
        Event(
            goal_id=goal_id,
            event_type=EventType.PHASE_CHECKPOINT_RECORDED,
            payload={"phase_id": phase_id, "checkpoint": checkpoint.model_dump()},
        ),
        guard=guard,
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
