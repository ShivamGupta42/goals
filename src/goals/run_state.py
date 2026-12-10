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

from collections.abc import Sequence
from pathlib import Path

from goals.brief import build_goal_brief
from goals.handoff import is_work_record
from goals.models import Event, EventType, GoalStatus, PhaseStatus
from goals.runner.decide import RunState, StepState
from goals.runtime import _existing_goal_ids, active_goal_dir, failed_review_count
from goals.storage import EventStore, GoalsError, derive_snapshot

#: Goals that need nothing more, so they never make the choice of goal ambiguous.
_FINISHED = (GoalStatus.COMPLETE, GoalStatus.FAILED)
#: The one status in which the agent's work goes on. A goal in any other status that
#: the brief says waits on the agent (paused, blocked) is not driven on: its status
#: becomes `waiting_on`, and the decision core stops the run as stuck.
_WORK_GOES_ON = (GoalStatus.ACTIVE,)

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
      and the Stop hook use it), with "no one" written "none". When the brief says
      the agent but the goal's status is not active (paused, blocked), it is the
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
    events = EventStore(goal_dir).read_events()
    snapshot = derive_snapshot(events)
    waiting: str = build_goal_brief(snapshot).waiting_on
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
