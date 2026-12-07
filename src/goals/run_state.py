"""Read a goal for an unattended run: which goal to run, and its state between steps.

    goal_dir = find_goal(folder)                     # refuses when it is not clear which goal
    start = event_offset(goal_dir)                   # where this run begins in the goal's log
    state = read_run_state(goal_dir, since_event=start)
    decision = decide(ledger, state, stop_requested(...))

The runner's own modules (`goals/runner/`) import nothing from the engine, so the
loop can be tested and reused on its own. This module is the bridge: it turns a
goal's event log into the decision core's `RunState`, and the session starter's
end state into the decision core's step state. The loop (`goals.run_loop`) calls
it, the Claude Code agent (`goals.run_claude`) calls `step_state`, and the command
(`goals.run_command`) calls `find_goal`.

It writes no event, no file in the goal's folder or its working files, and
nothing under GOALS_HOME. The brief it builds runs the same checks `goals check`
and the Stop hook run: git queries and a scan of the installed skills. One of
them, `git status` in another worktree of the repo, can refresh that worktree's
git index (git's own cache of file times); nothing of the goal's changes.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from goals.brief import build_goal_brief
from goals.checkpoints import checkpoint_is_asked, replies_since_asked
from goals.handoff import is_work_record
from goals.models import (
    CheckpointStatus,
    Event,
    EventType,
    GoalBriefAction,
    GoalSnapshot,
    GoalStatus,
    PhaseCheckpoint,
    PhaseStatus,
)
from goals.runner.decide import RunState, StepState
from goals.runtime import _existing_goal_ids, active_goal_dir, failed_review_count
from goals.storage import EventStore, GoalsError, derive_snapshot

#: Goals that need nothing more, so they never make the choice of goal ambiguous.
_FINISHED = (GoalStatus.COMPLETE, GoalStatus.FAILED)
#: The one status in which the agent's work goes on. A goal in any other status that
#: the brief says waits on the agent (paused, blocked) is not driven on: its status
#: becomes `waiting_on`, and the decision core stops the run as stuck.
_WORK_GOES_ON = (GoalStatus.ACTIVE,)
#: The statuses in which the reply hook records a reply (`agent_hooks._RECORDING_STATUSES`,
#: written out: views do not import hooks).
_HOOK_RECORDS = (GoalStatus.ACTIVE, GoalStatus.BLOCKED)

#: How the session starter (`goals.runner.claude.State`) names the end of a session, and
#: what the decision core calls it. Anything else is an error.
_STEP_STATES: dict[str, StepState] = {
    "finished": "ok",
    "budget_hit": "budget_hit",
    "timed_out": "timed_out",
    "stopped": "stopped",
    "error": "error",
    "didnt_start": "did_not_start",
}


def find_goal(folder: Path, goal_id: str | None = None) -> Path:
    """The goal folder an unattended run in `folder` works on, or GoalsError saying why not.

    The lookup is the engine's own (`active_goal_dir`): the one every `goals`
    command run in `folder` uses, so the run and its agent sessions see one goal.

    - With no id, the one goal in `folder` that is not complete or failed. When
      there are several, it refuses and names them. A goal whose log cannot be read
      counts as in progress, so it can never be passed over by mistake. When every
      goal is finished, the engine's pick is returned: a complete goal ends the run
      as done, a failed one as stuck.
    - With an id, that goal, which must be in `folder`.
    - Either way it refuses a goal other than the engine's pick (the most recently
      updated one): the agent's own `goals` commands would record work on that one.
    """
    picked = active_goal_dir(folder)  # GoalsError, with the engine's hint, when there is none
    goals = picked.parent
    ids = sorted({*_existing_goal_ids(goals.parents[1]), picked.name})
    if goal_id is None:
        live = [name for name in ids if _in_progress(goals / name)]
        if len(live) > 1:
            raise GoalsError(
                f"{len(live)} goals are in progress in {goals.parents[1]}: {', '.join(live)}. "
                "Name the one to run."
            )
        chosen = goals / live[0] if live else picked
    elif goal_id in ids:
        chosen = goals / goal_id
    else:
        raise GoalsError(f"No goal {goal_id!r} in {goals.parents[1]}. Goals here: {', '.join(ids)}.")
    if chosen != picked:
        raise GoalsError(
            f"Goal {chosen.name} is not the one `goals` commands in {goals.parents[1]} act on: "
            f"they act on {picked.name}, the most recently updated, so the agent would record "
            f"its work there. Run {chosen.name} from a folder of its own (a worktree)."
        )
    return chosen


def _in_progress(goal_dir: Path) -> bool:
    try:
        return EventStore(goal_dir).snapshot().status not in _FINISHED
    except Exception:  # noqa: BLE001 - an unreadable log: its state is unknown, so count it
        return True


def read_run_state(goal_dir: Path, *, since_event: int = 0) -> RunState:
    """The goal as the decision core reads it, from one read of its log.

    - `waiting_on` is the brief's own answer (`build_goal_brief`, as `goals check`
      and the Stop hook use it), with "no one" written "none", but for one state the
      engine has no name for: a question put to you that a recorded reply already
      answers (`answered_questions`) is the agent's to close, so when nothing else
      waits on you the goal waits on the agent, and the run does not ask you again.
      The brief itself is not changed: `goals check` still says it waits on you.
      When the brief says the agent but the goal's status is not active (paused, blocked), it is the
      status instead, such as "paused". Any value but "you", "agent" and "none"
      makes the decision core stop the run as stuck, so the run never drives on a
      goal that is not open for work, and a failed goal ("none", not complete)
      ends as stuck too.
    - `complete` is the goal's status being complete; `phase_id` is its current
      phase, or None; `accepted` is the number of accepted phases.
    - `event_count` counts the events that record the agent's work, by the engine's
      own test (`handoff.is_work_record`): not the person's replies the reply hook
      recorded, and not session notes. The session-start and Stop hooks write no
      event; a reply can arrive while a session runs and is not the agent's doing;
      and every session is told to write a note before it stops, so a session that
      wrote only its note did nothing, and counts as silent.
    - `failed_reviews` counts failed reviews per phase by the engine's own rule
      (since the phase was last accepted; one waiting on the person is not
      counted), only among the events from index `since_event` of the whole log
      on (see `count_failed_reviews`). Pass `event_offset(goal_dir)` from when the run
      began, so reviews a goal failed before this run cannot stop it at its first
      step. That number is the log's length, not `event_count`.
    """
    return run_state_of(EventStore(goal_dir).read_events(), since_event=since_event)


def read_goal(goal_dir: Path, *, since_event: int = 0) -> tuple[RunState, list[RecordedReply]]:
    """`read_run_state` and `recorded_replies` from one read of the goal's log, so nothing can
    be recorded between the two."""
    events = EventStore(goal_dir).read_events()
    return run_state_of(events, since_event=since_event), replies_in(events)


def run_state_of(events: Sequence[Event], *, since_event: int = 0) -> RunState:
    """`read_run_state` from events already read."""
    snapshot = derive_snapshot(list(events))
    waiting: str = build_goal_brief(snapshot).waiting_on
    if waiting == "you":
        answered = answered_questions(snapshot)
        if answered:  # the agent's turn if nothing else waits on you: it closes them
            waiting = build_goal_brief(_as_if_closed(snapshot, answered)).waiting_on
    if waiting == "no one":
        waiting = "none"
    elif waiting == "agent" and snapshot.status not in _WORK_GOES_ON:
        waiting = str(snapshot.status)
    return RunState(
        complete=snapshot.status == GoalStatus.COMPLETE,
        waiting_on=waiting,  # type: ignore[arg-type]
        phase_id=snapshot.current_phase,
        accepted=sum(1 for phase in snapshot.phases if phase.status == PhaseStatus.ACCEPTED),
        event_count=sum(1 for event in events if is_work_record(event)),
        failed_reviews=count_failed_reviews(events, since_event=since_event),
    )


@dataclass(frozen=True)
class AnsweredQuestion:
    """A question put to the person that their reply answers, not yet closed by the agent."""

    phase_id: str
    checkpoint_id: str
    reply_id: str  # the latest reply that may close it (`replies_since_asked`)
    reply_text: str  # its words, as recorded


def answered_questions(snapshot: GoalSnapshot) -> list[AnsweredQuestion]:
    """Each checkpoint put to the person (`checkpoint_is_asked`) with a reply recorded since
    that the engine would let close it (`replies_since_asked`: after it was asked, from the
    asking session when one is known, not already cited, not a host notice).

    The engine has no state of its own for "asked, answered, not closed": the checkpoint
    stays asked, so the brief still says the goal waits on you, until the agent closes it
    citing the reply. Any session may then close it (the reply is found whichever session
    closes it), so this is the agent's turn, not the person's.
    """
    found = []
    for phase in snapshot.phases:
        for checkpoint in phase.checkpoints:
            if not checkpoint_is_asked(checkpoint):
                continue
            replies = replies_since_asked(snapshot, checkpoint)
            if replies:
                found.append(AnsweredQuestion(phase.phase_id, checkpoint.checkpoint_id,
                                              replies[-1].message_id, replies[-1].text))
    return found


def answered_in(goal_dir: Path) -> list[AnsweredQuestion]:
    """`answered_questions` of the goal in `goal_dir`, from one read of its log."""
    return answered_questions(EventStore(goal_dir).snapshot())


@dataclass(frozen=True)
class OpenQuestion:
    """A question put to the person that no recorded reply answers yet."""

    phase_id: str
    checkpoint_id: str
    question: str  # its title, as put to the person
    detail: str  # what was put to them with it, when anything was
    asked_session: str  # the session that asked, as the engine stamped it ("" when unknown)


def open_questions(snapshot: GoalSnapshot) -> list[OpenQuestion]:
    """The checkpoints put to the person (`checkpoint_is_asked`), in any phase, that no reply
    recorded since answers (`replies_since_asked`), as the reply hook sees them."""
    return [OpenQuestion(phase.phase_id, checkpoint.checkpoint_id,
                         checkpoint.title or checkpoint.checkpoint_id,
                         checkpoint.asked_summary or checkpoint.summary,
                         checkpoint.asked_session)
            for phase in snapshot.phases for checkpoint in phase.checkpoints
            if checkpoint_is_asked(checkpoint) and not replies_since_asked(snapshot, checkpoint)]


def other_asks(snapshot: GoalSnapshot) -> list[GoalBriefAction]:
    """The brief's items for the person that are not questions put to them (a decision, a
    review that needs them), with the questions they already answered left out."""
    answered = answered_questions(snapshot)
    brief = build_goal_brief(_as_if_closed(snapshot, answered) if answered else snapshot)
    return [action for action in brief.user_actions if action.source != "checkpoint"]


def _as_if_closed(snapshot: GoalSnapshot, answered: list[AnsweredQuestion]) -> GoalSnapshot:
    """A copy of the goal with the answered questions no longer put to the person: still
    open and required as they were, so their phase still waits on the agent to close them."""
    copy = snapshot.model_copy(deep=True)
    wanted = {(item.phase_id, item.checkpoint_id) for item in answered}
    for phase in copy.phases:
        for checkpoint in phase.checkpoints:
            if (phase.phase_id, checkpoint.checkpoint_id) in wanted:
                _no_longer_asked(checkpoint)
    return copy


def _no_longer_asked(checkpoint: PhaseCheckpoint) -> None:
    checkpoint.needs_user = False
    if checkpoint.status == CheckpointStatus.NEEDS_USER:
        checkpoint.status = CheckpointStatus.PENDING


@dataclass(frozen=True)
class ReplyRoute:
    """Where the person's reply to a goal waiting on them goes (`reply_route`)."""

    #: "resume": the session that asked, one of this run's; "fresh": a new session, since
    #: no question is open (the wait comes from a decision or another item); "attended":
    #: not deliverable by the run, so the person answers in an attended session.
    kind: Literal["resume", "fresh", "attended"]
    session_id: str | None  # resume: the session; attended: the one that asked, when known
    why: str = ""  # attended: why the run cannot deliver it


def reply_route(goal_dir: Path, sessions: Collection[str]) -> ReplyRoute:
    """Where a reply to the goal goes, given this run's own session ids (its ledger's).

    The open questions are the checkpoints put to the person that no recorded reply
    answers yet, in any phase, as the reply hook sees them (`agent_hooks.record_user_prompt`).

    - None open: the wait comes from something else (a decision, another item the brief
      names), and no session asked: "fresh".
    - All asked from one session, which is one of `sessions`, in a goal the reply hook
      records for (active or blocked): "resume" that session, so the hook records the
      reply in it, tied to the question.
    - Otherwise "attended", saying why: no asking session was recorded, the questions came
      from several sessions, the session is not one of this run's (an id that is not ours
      could be any conversation on this machine), or the hook would record nothing. Its
      `session_id` and `why` name an asking session only when its id is a UUID.
    """
    snapshot = EventStore(goal_dir).snapshot()
    open_ = open_questions(snapshot)
    if not open_:
        return ReplyRoute("fresh", None)
    asked = sorted({question.asked_session for question in open_})
    if len(asked) > 1:
        named = ", ".join(_shown_id(name) or ("one whose id is not a UUID" if name else "unknown")
                          for name in asked)
        return ReplyRoute("attended", None, "the open questions were asked in more than one "
                          f"session ({named})")
    (session,) = asked
    if not session:
        return ReplyRoute("attended", None, "no session was recorded when the question was "
                          "asked, so the run cannot tell which conversation to answer in")
    if session not in sessions:
        shown = _shown_id(session)
        if shown is None:
            return ReplyRoute("attended", None, "the question was asked in a session whose "
                              "recorded id is not a UUID, so it is not one of this run's and "
                              "is not named here")
        return ReplyRoute("attended", shown, f"the question was asked in session {shown}, "
                          "which is not one of this run's sessions: it could be any "
                          "conversation on this machine")
    if snapshot.status not in _HOOK_RECORDS:
        return ReplyRoute("attended", _shown_id(session), f"the goal is {snapshot.status}, and "
                          "the reply hook records no reply for it")
    return ReplyRoute("resume", session)


def _shown_id(text: str) -> str | None:
    """A recorded session id, when it is a UUID in its usual form; None otherwise. A session
    may stamp a question with any id it likes (it sets the variable the engine reads), so
    only a UUID is ever named in text a person is told to copy."""
    try:
        return text if str(uuid.UUID(text)) == text.lower() else None
    except (ValueError, AttributeError, TypeError):
        return None


def one_line(text: object) -> str:
    """Text the goal holds, as one line of plain text for a message a person reads: no
    backticks, no control characters, blank space collapsed, which makes it harder to pose as a
    command."""
    kept = "".join(ch for ch in str(text).replace("`", "") if ch.isprintable() or ch.isspace())
    return " ".join(kept.split())


@dataclass(frozen=True)
class RecordedReply:
    """A reply the goal's log holds as the person's: its words and the session it came from."""

    text: str
    session_id: str


def recorded_replies(goal_dir: Path) -> list[RecordedReply]:
    """Every reply the goal's log holds, in order: each `user_message_recorded` event,
    whoever wrote it (the reply hook writes them, but the engine counts any such event as
    the person's words, so the run counts them all). For the loop's tripwire: a step may
    add none, and a step that delivers a reply exactly that one."""
    return replies_in(EventStore(goal_dir).read_events())


def replies_in(events: Sequence[Event]) -> list[RecordedReply]:
    """`recorded_replies` from events already read."""
    found = []
    for event in events:
        if event.event_type != EventType.USER_MESSAGE_RECORDED:
            continue
        message = event.payload.get("message") if isinstance(event.payload, dict) else None
        message = message if isinstance(message, dict) else {}
        found.append(RecordedReply(str(message.get("text", "")),
                                   str(message.get("session_id", ""))))
    return found


def event_offset(goal_dir: Path) -> int:
    """How many events the goal's log holds, replies included: a run's `since_event`."""
    return len(EventStore(goal_dir).read_events())


def count_failed_reviews(events: Sequence[Event], since_event: int = 0) -> dict[str, int]:
    """Per phase id, its failed reviews among the events from index `since_event` on.

    The engine's own rule (`runtime.failed_review_count`, which the review gate's
    attempt cap uses): a review counts from the phase's last accept, and a review
    that waits on the person is not the agent failing, so it is not counted. A
    phase whose count is 0 is left out. A review with no phase id, or one that is
    not text, is skipped: a saved ledger keys its counts by phase id and would not
    load. `since_event` must be a whole number from 0 to the number of events; a
    larger one means the log is shorter than when the run began, so ValueError.
    """
    if (isinstance(since_event, bool) or not isinstance(since_event, int)
            or not 0 <= since_event <= len(events)):
        raise ValueError(f"since_event must be a whole number from 0 to {len(events)}, the "
                         f"events in the goal's log; got {since_event!r}")
    window = events[since_event:]
    phases = dict.fromkeys(
        phase for event in window if event.event_type == EventType.PHASE_REVIEWED
        for phase in [event.payload.get("phase_id")] if isinstance(phase, str) and phase
    )
    counts = {phase: failed_review_count(window, phase) for phase in phases}
    return {phase: count for phase, count in counts.items() if count}


def step_state(session_state: object) -> StepState:
    """The decision core's name for how a session ended: `finished` is `ok`,
    `didnt_start` is `did_not_start`, the rest keep their names, and anything
    unknown is `error`."""
    return _STEP_STATES.get(session_state, "error") if isinstance(session_state, str) else "error"
