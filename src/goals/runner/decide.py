"""Decide, with no model involved, whether an unattended run takes another step.

    decision = decide(ledger, state, stop_requested)
    if decision.kind == "continue":
        ledger = start_step(ledger, ...)       # then save, run the session, read the goal again
        ledger = after_step(ledger, before, after, outcome)  # or its two halves, see there
        decision = decide(ledger, after, stop_requested, outcome)

`decide` reads only the run's ledger and the goal's state, both passed in, so the
same inputs always give the same decision. It imports nothing from the rest of
`goals` beyond the ledger beside it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

from goals.runner.ledger import FLOAT_SLACK, Ledger, close_step

EXIT_DONE = 0
#: Not a decision of the rules below: the loop refuses your reply with it (and the command
#: anything it refuses before a session starts), so nothing was sent.
EXIT_REFUSED = 1
EXIT_NEEDS_YOU = 2
EXIT_CAP = 3
EXIT_STUCK = 4
EXIT_AGENT_ERROR = 5
EXIT_STOPPED = 130

#: How a step's session ended. `budget_hit`, `tokens_hit` and `timed_out` mean the step
#: reached its own money allotment, token allotment or clock; the run's caps then decide
#: what happens next.
#: `stopped` means its session was stopped because you asked the run to stop.
StepState = Literal["ok", "budget_hit", "tokens_hit", "timed_out", "stopped",
                    "did_not_start", "plugin_missing", "hooks_missing", "error"]
#: The only step states after which the run may go on. Any other state but `stopped`,
#: named in AGENT_ERRORS or not, is treated as an agent or tool error.
FINE_STATES = frozenset({"ok", "budget_hit", "tokens_hit", "timed_out"})
#: Step states that mean the agent tool itself failed, so the run must not go on.
AGENT_ERRORS = frozenset({"did_not_start", "plugin_missing", "hooks_missing", "error"})

Kind = Literal["continue", "done", "needs_you", "cap_hit", "stuck", "agent_error", "stopped",
               "refused"]


@dataclass(frozen=True)
class RunState:
    """The goal as the runner reads it between steps."""

    complete: bool
    waiting_on: Literal["you", "agent", "none"]
    phase_id: str | None  # the current phase
    accepted: int  # phases accepted so far
    event_count: int  # events in the goal's log that record the agent's work (goals.run_state)
    failed_reviews: dict[str, int] = field(default_factory=dict)  # phase id -> failed reviews


@dataclass(frozen=True)
class StepOutcome:
    """The few facts the runner reads from a finished session."""

    state: StepState
    cost_usd: float | None  # this step's own spend; None when the tool did not report it
    tokens: int | None  # likewise
    seconds: float
    session_id: str | None = None  # when the tool reports an id the runner did not choose
    detail: str | None = None
    left_running: int | None = None  # a process group the step could not stop


@dataclass(frozen=True)
class Decision:
    kind: Kind
    reason: str
    exit_code: int | None  # None for "continue": the run goes on


def decide(
    ledger: Ledger, state: RunState, stop_requested: bool, outcome: StepOutcome | None = None
) -> Decision:
    """What the run does next. The first rule that matches wins:

    1. A stop request from the person, or a step whose session was stopped at their
       request (`outcome` in state `stopped`): stopped (130).
    2. The goal is complete: done (0).
    3. The step just run (`outcome`) ended in an agent or tool error, or in any
       state not known to be fine: agent_error (5).
    4. A money, token, active-time or step cap is reached: cap_hit (3).
    5. The goal waits on you: needs_you (2).
    6. The current phase has failed review `max_failed_reviews` times: stuck (4).
    7. The stall count reaches `max_stalled_steps`: stuck (4). A step that got no
       phase accepted adds 1, and a silent step (the goal's log did not grow)
       counts double.
    8. The goal waits on no one, or on anything but you or the agent, and is not
       complete: stuck (4).
    9. Otherwise, with the goal waiting on the agent: continue.

    A complete goal needs nothing more, so it is done even when the step that
    finished it also reached a cap (the reason says so). Caps come before
    needs-you because a reply to a question would start another session past the
    cap. Waiting on you comes before the stuck rules, so a goal waiting on a
    decision is never mistaken for a stalled one.

    The error rule reads `outcome`, which only the loop has, right after a step. A
    run that is resumed later passes none, so a fixed tool is not blamed for an
    old failure. A ledger with a step still open raises ValueError: charge it with
    `charge_interrupted` first. Nothing here reads a clock: active time is the sum
    of step durations.
    """
    open_step = ledger.open_step()
    if open_step is not None:
        raise ValueError(f"step {open_step.number} has no result yet: "
                         "close it, or charge it with charge_interrupted, before deciding")
    if stop_requested or (outcome is not None and outcome.state == "stopped"):
        return Decision("stopped", "stopped by you", EXIT_STOPPED)
    if state.complete:
        reached = _caps_reached(ledger)
        also = f" (a cap was reached too: {'; '.join(reached)})" if reached else ""
        return Decision("done", "the goal is complete" + also, EXIT_DONE)
    if outcome is not None and outcome.state not in FINE_STATES:
        detail = f": {outcome.detail}" if outcome.detail else ""
        return Decision("agent_error", f"the last step ended with {outcome.state!r}{detail}",
                        EXIT_AGENT_ERROR)
    reached = _caps_reached(ledger)
    if reached:
        return Decision("cap_hit", "cap reached: " + "; ".join(reached), EXIT_CAP)
    if state.waiting_on == "you":
        return Decision("needs_you", "the goal is waiting on you", EXIT_NEEDS_YOU)
    caps = ledger.caps
    if caps.max_failed_reviews is not None and state.phase_id is not None:
        # The ledger keeps the highest count seen, so a lower one read later cannot lift the limit.
        failed = max(state.failed_reviews.get(state.phase_id, 0),
                     ledger.failed_reviews.get(state.phase_id, 0))
        if failed >= caps.max_failed_reviews:
            return Decision("stuck", f"phase {state.phase_id} has failed its review {failed} times",
                            EXIT_STUCK)
    if caps.max_stalled_steps is not None and ledger.stalled_steps >= caps.max_stalled_steps:
        return Decision("stuck", f"stall count {ledger.stalled_steps} reached its cap of "
                        f"{caps.max_stalled_steps} (a step with no phase accepted counts 1, "
                        "a silent one counts double)", EXIT_STUCK)
    if state.waiting_on != "agent":
        return Decision("stuck", f"the goal waits on {state.waiting_on!r}, not on you or the "
                        "agent, and is not complete", EXIT_STUCK)
    return Decision("continue", "next step", None)


def _caps_reached(ledger: Ledger) -> list[str]:
    """Each cap the run has reached, in a fixed order. A cap counts once the total meets it.

    Money counts as reaching its cap within FLOAT_SLACK, so float noise in a sum of
    cents cannot leave a run just under its cap with nothing left to allot.
    """
    caps, hits = ledger.caps, []
    if caps.money_usd is not None and ledger.spent_usd >= caps.money_usd - FLOAT_SLACK:
        hits.append(f"money ${ledger.spent_usd:.2f} of ${caps.money_usd:.2f}")
    if caps.tokens is not None and ledger.tokens_used >= caps.tokens:
        hits.append(f"tokens {ledger.tokens_used} of {caps.tokens}")
    if caps.active_hours is not None and ledger.active_seconds >= caps.active_hours * 3600:
        hits.append(f"active time {ledger.active_seconds / 3600:.2f} h of {caps.active_hours} h")
    if caps.max_steps is not None and ledger.steps >= caps.max_steps:
        hits.append(f"steps {ledger.steps} of {caps.max_steps}")
    return hits


def after_step(ledger: Ledger, before: RunState, after: RunState, outcome: StepOutcome) -> Ledger:
    """Close the open step with its outcome, then update the stall count and failed reviews.

    The two halves are `close_with_outcome` and `count_progress`. A loop that must
    save what the step spent before it reads the goal again calls them one by one.
    """
    return count_progress(close_with_outcome(ledger, outcome), before, after, outcome)


def close_with_outcome(ledger: Ledger, outcome: StepOutcome) -> Ledger:
    """Close the open step with the figures the step reported. Needs no read of the goal."""
    return close_step(ledger, result=outcome.state, cost_usd=outcome.cost_usd,
                      tokens=outcome.tokens, seconds=outcome.seconds,
                      session_id=outcome.session_id, detail=outcome.detail,
                      left_running=outcome.left_running)


def count_progress(ledger: Ledger, before: RunState, after: RunState,
                   outcome: StepOutcome) -> Ledger:
    """Update the stall count and failed reviews from the goal read before and after a step.

    The stall count goes back to 0 when the step got a phase accepted, and up by 1
    when it did not, so a silent step (the goal's log did not grow at all) counts
    double. A step whose state is not in FINE_STATES leaves the count alone: the
    run stops on the error, or on your stop, not on a stall. Failed reviews keep the
    highest count seen per phase.
    """
    reviews = dict(ledger.failed_reviews)
    for phase, count in after.failed_reviews.items():
        reviews[phase] = max(reviews.get(phase, 0), count)
    stalled = ledger.stalled_steps
    if outcome.state in FINE_STATES:
        stalled = 0 if after.accepted > before.accepted else stalled + 1
        if after.event_count == before.event_count:
            stalled += 1
    return replace(ledger, stalled_steps=stalled, failed_reviews=reviews)
