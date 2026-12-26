"""Tests for the unattended run's decision core: goals.runner.ledger and goals.runner.decide.

Pure code: no model, no agent session, no clock. The only files are ledgers under tmp_path.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from goals.runner.decide import (
    Decision,
    RunState,
    StepOutcome,
    after_step,
    close_with_outcome,
    count_progress,
    decide,
)
from goals.runner.ledger import (
    Caps,
    Ledger,
    charge_interrupted,
    close_step,
    from_json,
    load_ledger,
    save_ledger,
    session_spend,
    start_step,
    to_json,
)

NOW = "2026-12-06T10:00:00Z"
#: A money cap far above anything a test spends, for tests about other caps.
FAR = Caps(money_usd=1000.0)
#: Written out here, not read from the code, so a change there must change the tests too.
DONE, NEEDS_YOU, CAP_HIT, STUCK, AGENT_ERROR, STOPPED = 0, 2, 3, 4, 5, 130
ERROR_STATES = ["did_not_start", "plugin_missing", "hooks_missing", "error"]


def state(**changes) -> RunState:
    """A goal mid-way: not complete, waiting on the agent, in phase P2, nothing failed."""
    fields = dict(complete=False, waiting_on="agent", phase_id="P2", accepted=1, event_count=10,
                  failed_reviews={})
    fields.update(changes)
    return RunState(**fields)


def outcome(**changes) -> StepOutcome:
    fields = dict(state="ok", cost_usd=0.25, tokens=1000, seconds=60.0, session_id=None,
                  detail=None)
    fields.update(changes)
    return StepOutcome(**fields)


def started(ledger: Ledger, n: int = 1, **changes) -> Ledger:
    fields = dict(session_id=f"S-{n}", phase_id="P2", started_at=NOW,
                  allotment_usd=None if ledger.caps.money_usd is None else 0.5,
                  allotment_tokens=None if ledger.caps.tokens is None else 2000)
    fields.update(changes)
    return start_step(ledger, **fields)


def one_step(ledger: Ledger, before: RunState, after: RunState, result: StepOutcome,
             n: int = 1) -> Ledger:
    return after_step(started(ledger, n), before, after, result)


# --- Caps -------------------------------------------------------------------------------


@pytest.mark.parametrize("caps", [
    Caps(),
    Caps(active_hours=4, step_minutes=30, max_steps=25, max_failed_reviews=3,
         max_stalled_steps=3),
], ids=["no caps at all", "every cap but money and tokens"])
def test_caps_without_money_or_tokens_are_rejected(caps: Caps) -> None:
    with pytest.raises(ValueError, match="money cap or a token cap"):
        caps.validate()
    with pytest.raises(ValueError, match="money cap or a token cap"):
        Ledger(caps=caps)


@pytest.mark.parametrize("caps", [Caps(money_usd=5.0), Caps(tokens=100_000),
                                  Caps(money_usd=5.0, tokens=100_000)])
def test_a_money_or_token_cap_is_enough(caps: Caps) -> None:
    caps.validate()
    assert Ledger(caps=caps).spent_usd == 0.0


@pytest.mark.parametrize("changes", [
    {"money_usd": 0}, {"money_usd": -1.0}, {"money_usd": float("nan")},
    {"money_usd": float("inf")}, {"tokens": 0}, {"max_steps": -3}, {"step_minutes": 0},
    {"max_failed_reviews": True}, {"active_hours": "4"},
])
def test_caps_must_be_numbers_above_zero(changes: dict) -> None:
    with pytest.raises(ValueError, match="above zero"):
        replace(Caps(money_usd=5.0, tokens=100), **changes).validate()


def test_an_active_hours_cap_needs_minutes_per_step() -> None:
    # Without a step clock, a step that reports no usable time could not be charged any.
    with pytest.raises(ValueError, match="step_minutes"):
        Caps(money_usd=5.0, active_hours=1.0).validate()
    Caps(money_usd=5.0, active_hours=1.0, step_minutes=30).validate()


def test_a_saved_ledger_without_money_or_token_cap_does_not_load(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    data = json.loads(to_json(Ledger(caps=Caps(money_usd=5.0))))
    data["caps"]["money_usd"] = None
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="money cap or a token cap"):
        load_ledger(path)


# --- The "continues, stops or waits" table ----------------------------------------------


def test_a_phase_accepted_and_goal_not_complete_continues() -> None:
    before, after = state(accepted=1, event_count=10), state(accepted=2, event_count=14)
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0, max_stalled_steps=1)), before, after,
                      outcome())
    assert ledger.stalled_steps == 0
    assert decide(ledger, after, False) == Decision("continue", "next step", None)


def test_a_failed_review_under_the_cap_continues() -> None:
    before = state(event_count=10)
    after = state(event_count=13, failed_reviews={"P2": 2})
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0, max_failed_reviews=3)), before, after,
                      outcome())
    assert decide(ledger, after, False).kind == "continue"


def test_failed_reviews_on_a_phase_reaching_the_cap_is_stuck() -> None:
    now_state = state(failed_reviews={"P2": 3})
    decision = decide(Ledger(caps=Caps(money_usd=5.0, max_failed_reviews=3)), now_state,
                      False)
    assert (decision.kind, decision.exit_code) == ("stuck", STUCK)
    assert "P2" in decision.reason and "3" in decision.reason


def test_failed_reviews_count_only_for_the_current_phase() -> None:
    now_state = state(phase_id="P3", failed_reviews={"P2": 5, "P3": 1})
    decision = decide(Ledger(caps=Caps(money_usd=5.0, max_failed_reviews=3)), now_state,
                      False)
    assert decision.kind == "continue"


def test_the_ledger_keeps_failed_reviews_the_state_no_longer_shows() -> None:
    # The run keeps its own count, so a lower count read later cannot lift the limit.
    ledger = replace(Ledger(caps=Caps(money_usd=5.0, max_failed_reviews=3)),
                     failed_reviews={"P2": 3})
    decision = decide(ledger, state(failed_reviews={"P2": 1}), False)
    assert decision.kind == "stuck"


def test_a_stall_count_at_the_cap_is_stuck() -> None:
    ledger = replace(Ledger(caps=Caps(money_usd=5.0, max_stalled_steps=3)), stalled_steps=3)
    decision = decide(ledger, state(), False)
    assert (decision.kind, decision.exit_code) == ("stuck", STUCK)
    assert "stall count 3" in decision.reason and "counts double" in decision.reason


def test_no_current_phase_counts_no_failed_reviews() -> None:
    ledger = replace(Ledger(caps=Caps(money_usd=5.0, max_failed_reviews=3)),
                     failed_reviews={"P2": 5})
    decision = decide(ledger, state(phase_id=None, failed_reviews={"P2": 5}), False)
    assert decision.kind == "continue"


def test_waiting_on_you_needs_you() -> None:
    decision = decide(Ledger(caps=FAR), state(waiting_on="you"), False)
    assert (decision.kind, decision.exit_code) == ("needs_you", NEEDS_YOU)


def test_waiting_on_a_decision_is_not_mistaken_for_stuck() -> None:
    # A goal that waits on the person also looks stalled: the person must be told.
    ledger = replace(Ledger(caps=Caps(money_usd=5.0, max_stalled_steps=3, max_failed_reviews=3)),
                     stalled_steps=5, failed_reviews={"P2": 4})
    decision = decide(ledger, state(waiting_on="you"), False)
    assert (decision.kind, decision.exit_code) == ("needs_you", NEEDS_YOU)


@pytest.mark.parametrize("waiting", ["none", "no one", "Agent", ""])
def test_waiting_on_anything_but_you_or_the_agent_does_not_continue(waiting: str) -> None:
    decision = decide(Ledger(caps=FAR), state(waiting_on=waiting), False)
    assert (decision.kind, decision.exit_code) == ("stuck", STUCK)
    assert repr(waiting) in decision.reason


def test_a_stop_request_stops() -> None:
    decision = decide(Ledger(caps=FAR), state(), True)
    assert (decision.kind, decision.exit_code) == ("stopped", STOPPED)


def test_a_step_stopped_at_your_request_stops_the_run_even_with_the_stop_file_gone() -> None:
    # The agent stopped its session because the stop file was there; it may have been
    # removed before the loop looked again. The run still ends as stopped, not as an error.
    stopped = outcome(state="stopped", cost_usd=None, tokens=None, detail="stopped on request")
    ledger = one_step(replace(Ledger(caps=FAR), stalled_steps=1), state(event_count=10),
                      state(event_count=10), stopped)
    assert ledger.stalled_steps == 1  # a step cut short by you is not a stall
    assert ledger.records[-1].result == "stopped"
    decision = decide(ledger, state(event_count=10), False, stopped)
    assert (decision.kind, decision.exit_code) == ("stopped", STOPPED)
    assert decide(ledger, state(event_count=10), False).kind == "continue"  # once resumed


@pytest.mark.parametrize("bad", ERROR_STATES)
def test_a_step_that_failed_to_run_is_an_agent_error(bad: str) -> None:
    failed = outcome(state=bad, cost_usd=0.0, tokens=0, detail="goals plugin absent")
    ledger = one_step(Ledger(caps=FAR), state(), state(), failed)
    decision = decide(ledger, state(), False, failed)
    assert (decision.kind, decision.exit_code) == ("agent_error", AGENT_ERROR)
    assert bad in decision.reason and "goals plugin absent" in decision.reason


@pytest.mark.parametrize("fine", ["ok", "budget_hit", "timed_out"])
def test_a_step_cut_short_by_its_own_limit_is_not_an_agent_error(fine: str) -> None:
    ended = outcome(state=fine)
    ledger = one_step(Ledger(caps=FAR), state(event_count=10), state(event_count=12), ended)
    assert decide(ledger, state(event_count=12), False, ended).kind == "continue"


@pytest.mark.parametrize("unknown", ["finished", "didnt_start", "OK", "crashed", ""])
def test_a_step_state_that_is_not_known_to_be_fine_is_an_agent_error(unknown: str) -> None:
    odd = outcome(state=unknown)
    ledger = one_step(replace(Ledger(caps=FAR), stalled_steps=1), state(event_count=10),
                      state(event_count=10), odd)
    assert ledger.stalled_steps == 1  # left alone, as for a named error
    decision = decide(ledger, state(event_count=10), False, odd)
    assert (decision.kind, decision.exit_code) == ("agent_error", AGENT_ERROR)
    assert repr(unknown) in decision.reason


def test_a_resumed_run_is_not_blamed_for_an_old_tool_error() -> None:
    failed = outcome(state="plugin_missing", cost_usd=0.0, tokens=0)
    ledger = one_step(Ledger(caps=FAR), state(), state(), failed)
    assert decide(ledger, state(), False, failed).kind == "agent_error"
    assert decide(ledger, state(), False).kind == "continue"  # the tool was fixed; resume


def test_the_goal_complete_is_done() -> None:
    decision = decide(Ledger(caps=FAR), state(complete=True, waiting_on="none"), False)
    assert decision == Decision("done", "the goal is complete", DONE)


# --- Caps, one at a time and together ----------------------------------------------------

AT_CAP = [
    ("money", Caps(money_usd=2.0), {"spent_usd": 2.0}, {"spent_usd": 1.99}),
    ("tokens", Caps(tokens=5000), {"tokens_used": 5000}, {"tokens_used": 4999}),
    ("active time", replace(FAR, active_hours=1.0, step_minutes=30),
     {"active_seconds": 3600.0},
     {"active_seconds": 3599.0}),
    ("steps", replace(FAR, max_steps=4), {"steps": 4}, {"steps": 3}),
]


@pytest.mark.parametrize("name, caps, reached, under", AT_CAP, ids=[row[0] for row in AT_CAP])
def test_each_cap_on_its_own(name: str, caps: Caps, reached: dict, under: dict) -> None:
    hit = decide(replace(Ledger(caps=caps), **reached), state(), False)
    assert (hit.kind, hit.exit_code) == ("cap_hit", CAP_HIT)
    assert name in hit.reason
    assert decide(replace(Ledger(caps=caps), **under), state(), False).kind == "continue"


def test_two_caps_at_once_name_both() -> None:
    ledger = replace(Ledger(caps=Caps(money_usd=2.0, max_steps=4)), spent_usd=2.5, steps=4)
    decision = decide(ledger, state(), False)
    assert (decision.kind, decision.exit_code) == ("cap_hit", CAP_HIT)
    assert "money" in decision.reason and "steps" in decision.reason


def test_minutes_per_step_alone_never_hits_a_cap() -> None:
    caps = replace(FAR, step_minutes=1.0)
    with pytest.raises(ValueError, match="money cap or a token cap"):
        replace(caps, money_usd=None).validate()
    ledger = replace(Ledger(caps=caps), active_seconds=10 * 3600.0, steps=50)
    assert decide(ledger, state(), False).kind == "continue"


def test_a_goal_complete_on_the_step_that_reaches_a_cap_is_done() -> None:
    ledger = replace(Ledger(caps=Caps(money_usd=2.0)), spent_usd=2.0)
    decision = decide(ledger, state(complete=True, waiting_on="none"), False)
    assert (decision.kind, decision.exit_code) == ("done", DONE)
    assert "cap was reached too" in decision.reason and "money" in decision.reason


# --- Precedence --------------------------------------------------------------------------

CHAIN = ["stopped", "done", "agent_error", "cap_hit", "needs_you", "stuck: reviews",
         "stuck: stalled", "stuck: waits on no one", "continue"]


def everything_on() -> tuple[Ledger, RunState, bool, StepOutcome | None]:
    caps = Caps(money_usd=2.0, max_failed_reviews=3, max_stalled_steps=3)
    failed = outcome(state="plugin_missing", cost_usd=0.0, tokens=0)
    ledger = one_step(Ledger(caps=caps), state(), state(), failed)
    ledger = replace(ledger, spent_usd=2.0, stalled_steps=3)
    return (ledger, state(complete=True, waiting_on="you", failed_reviews={"P2": 3}), True,
            failed)


def switch_off(rule: str, ledger: Ledger, now_state: RunState, stop: bool,
               last: StepOutcome | None):
    if rule == "stopped":
        stop = False
    elif rule == "done":
        now_state = replace(now_state, complete=False)
    elif rule == "agent_error":
        last = None
    elif rule == "cap_hit":
        ledger = replace(ledger, spent_usd=1.0)
    elif rule == "needs_you":
        now_state = replace(now_state, waiting_on="none")
    elif rule == "stuck: reviews":
        now_state = replace(now_state, failed_reviews={})
    elif rule == "stuck: stalled":
        ledger = replace(ledger, stalled_steps=0)
    elif rule == "stuck: waits on no one":
        now_state = replace(now_state, waiting_on="agent")
    return ledger, now_state, stop, last


def test_precedence_first_matching_rule_wins_in_documented_order() -> None:
    ledger, now_state, stop, last = everything_on()
    seen = []
    for rule in CHAIN:
        decision = decide(ledger, now_state, stop, last)
        label = decision.kind
        if decision.kind == "stuck":
            label += (": reviews" if "review" in decision.reason
                      else ": stalled" if "stall count" in decision.reason
                      else ": waits on no one")
        seen.append(label)
        ledger, now_state, stop, last = switch_off(rule, ledger, now_state, stop, last)
    assert seen == CHAIN


def test_precedence_is_written_in_the_docstring() -> None:
    rules = [line.strip() for line in (decide.__doc__ or "").splitlines()
             if re.match(r"\s*\d+\. ", line)]
    order = ["stop", "complete", "agent or tool error", "cap", "waits on you", "failed review",
             "stall count", "waits on no one", "Otherwise"]
    assert len(rules) == len(order), rules
    for rule, words in zip(rules, order):
        assert words in rule, (words, rule)


def test_stop_beats_even_a_finished_goal() -> None:
    assert decide(Ledger(caps=FAR), state(complete=True), True).kind == "stopped"


# --- Starting, closing and interrupted steps ---------------------------------------------


def test_start_step_records_an_open_step_and_counts_it() -> None:
    ledger = started(Ledger(caps=Caps(money_usd=5.0)), allotment_usd=0.9)
    assert ledger.steps == 1
    assert ledger.last_session_id == "S-1"
    assert ledger.open_step() is not None and ledger.open_step().allotment_usd == 0.9


def test_a_second_step_cannot_start_while_one_is_open() -> None:
    ledger = started(Ledger(caps=Caps(money_usd=5.0)))
    with pytest.raises(ValueError, match="still open"):
        started(ledger, 2)


@pytest.mark.parametrize("caps, changes, words", [
    (Caps(money_usd=5.0), {"allotment_usd": None}, "money"),
    (Caps(money_usd=5.0), {"allotment_usd": 5.01}, "money"),
    (Caps(tokens=1000), {"allotment_tokens": None}, "token"),
    (Caps(tokens=1000), {"allotment_tokens": 1001}, "token"),
])
def test_a_step_allotment_must_fit_under_a_set_cap(caps: Caps, changes: dict, words: str) -> None:
    with pytest.raises(ValueError, match=words):
        started(Ledger(caps=caps), **changes)


def test_an_allotment_of_exactly_what_is_left_is_accepted_and_a_cent_more_is_not() -> None:
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0, tokens=5000)), state(),
                      state(event_count=11), outcome(cost_usd=0.25, tokens=100))
    assert started(ledger, 2, allotment_usd=4.75, allotment_tokens=4900).steps == 2
    with pytest.raises(ValueError, match="money"):
        started(ledger, 2, allotment_usd=4.76, allotment_tokens=4900)
    with pytest.raises(ValueError, match="token"):
        started(ledger, 2, allotment_usd=4.75, allotment_tokens=4901)


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), True],
                         ids=["negative", "nan", "infinite", "bool"])
@pytest.mark.parametrize("caps, kind", [
    (Caps(tokens=50_000), "allotment_usd"),  # no money cap
    (Caps(money_usd=5.0), "allotment_tokens"),  # no token cap
    (Caps(money_usd=5.0, tokens=50_000), "allotment_usd"),
    (Caps(money_usd=5.0, tokens=50_000), "allotment_tokens"),
], ids=["money, no cap", "tokens, no cap", "money, capped", "tokens, capped"])
def test_an_allotment_that_is_not_a_usable_number_is_refused(bad, caps: Caps, kind: str) -> None:
    with pytest.raises(ValueError, match="allotment"):
        started(Ledger(caps=caps), **{kind: bad})


def test_float_noise_does_not_refuse_an_allotment_of_what_is_left() -> None:
    ledger = Ledger(caps=Caps(money_usd=2.0))
    for n in range(1, 15):
        ledger = one_step(ledger, state(), state(event_count=10 + n),
                          outcome(cost_usd=0.1, tokens=1), n=n)
    assert 2.0 - ledger.spent_usd < 0.6  # 14 tenths add up to a hair over 1.4
    assert started(ledger, 15, allotment_usd=0.6).steps == 15


def test_ten_steps_of_a_tenth_against_a_one_dollar_cap_stop_at_the_cap() -> None:
    ledger = Ledger(caps=Caps(money_usd=1.0))
    for n in range(1, 11):
        assert decide(ledger, state(), False).kind == "continue"
        ledger = after_step(started(ledger, n, allotment_usd=0.1), state(),
                            state(event_count=10 + n), outcome(cost_usd=0.1, tokens=1))
    assert ledger.spent_usd < 1.0  # the sum falls just short in floating point
    decision = decide(ledger, state(), False)
    assert (decision.kind, decision.exit_code) == ("cap_hit", 3)


def test_decide_refuses_a_ledger_with_an_open_step() -> None:
    ledger = started(Ledger(caps=Caps(money_usd=5.0)))
    with pytest.raises(ValueError, match="charge_interrupted"):
        decide(ledger, state(), False)


def test_an_interrupted_step_is_charged_its_whole_allotment(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0, tokens=50_000)), state(), state(),
                      outcome(cost_usd=0.25, tokens=1000, seconds=60.0))
    ledger = started(ledger, 2, allotment_usd=4.0, allotment_tokens=30_000)
    save_ledger(ledger, path)  # the runner dies here, mid-step

    charged = charge_interrupted(load_ledger(path))
    assert charged.spent_usd == pytest.approx(4.25)
    assert charged.tokens_used == 31_000
    assert charged.active_seconds == 60.0  # no step clock is set, so no time is guessed
    assert charged.steps == 2
    last = charged.records[-1]
    assert (last.result, last.cost_usd, last.tokens) == ("interrupted", 4.0, 30_000)
    assert charged.open_step() is None
    assert decide(charged, state(), False).kind == "continue"
    assert last.detail is None


def test_an_interrupted_step_keeps_a_note_on_what_was_found() -> None:
    ledger = started(Ledger(caps=Caps(money_usd=5.0)), allotment_usd=1.0)
    charged = charge_interrupted(ledger, detail="stopped the session left running (pid 7)")
    assert charged.records[-1].detail == "stopped the session left running (pid 7)"
    assert charge_interrupted(Ledger(caps=FAR), detail="x") == Ledger(caps=FAR)  # none open


def test_an_interrupted_step_is_charged_its_whole_clock_when_one_is_set() -> None:
    caps = Caps(money_usd=5.0, step_minutes=30)
    ledger = started(Ledger(caps=caps))
    assert charge_interrupted(ledger).active_seconds == 1800.0


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), True, "0.01", [0.01]],
                         ids=["negative", "nan", "infinite", "bool", "string", "list"])
def test_a_reported_figure_that_is_not_a_usable_number_is_charged_the_allotment(bad) -> None:
    caps = Caps(money_usd=5.0, tokens=50_000, step_minutes=10)
    ledger = started(Ledger(caps=caps), allotment_usd=2.0, allotment_tokens=9000)

    closed = close_step(ledger, result="ok", cost_usd=bad, tokens=bad, seconds=bad)

    assert (closed.spent_usd, closed.tokens_used, closed.active_seconds) == (2.0, 9000, 600.0)


def test_a_ledger_whose_totals_are_not_numbers_does_not_load() -> None:
    good = Ledger(caps=Caps(money_usd=5.0))
    for field_name in ("spent_usd", "tokens_used", "active_seconds"):
        for bad in ("NaN", "Infinity", "-3"):
            text = re.sub(rf'("{field_name}": )[0-9.]+', rf"\g<1>{bad}", to_json(good))
            assert f'"{field_name}": {bad}' in text
            with pytest.raises(ValueError, match=field_name):
                from_json(text)


def test_charging_with_no_open_step_changes_nothing() -> None:
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0)), state(), state(), outcome())
    assert charge_interrupted(ledger) == ledger


@pytest.mark.parametrize("missing, field, allotted", [
    ({"cost_usd": None}, "spent_usd", 0.5),
    ({"tokens": None}, "tokens_used", 2000),
])
def test_a_figure_the_tool_did_not_report_is_charged_its_allotment(
    missing: dict, field: str, allotted: float
) -> None:
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0, tokens=50_000)), state(),
                      state(event_count=12), outcome(**missing))
    assert getattr(ledger, field) == allotted


def test_close_step_needs_an_open_step() -> None:
    with pytest.raises(ValueError, match="no step is open"):
        close_step(Ledger(caps=FAR), result="ok", cost_usd=0.1, tokens=1, seconds=1.0)


def test_after_step_adds_spend_time_and_session() -> None:
    ledger = one_step(Ledger(caps=FAR), state(), state(event_count=11),
                      outcome(cost_usd=0.3, tokens=700, seconds=42.5, session_id="S-real"))
    assert (ledger.spent_usd, ledger.tokens_used, ledger.active_seconds) == (0.3, 700, 42.5)
    assert ledger.last_session_id == "S-real"
    assert ledger.records[-1].session_id == "S-real"


# --- The stall counter -------------------------------------------------------------------

STALL = [
    # name, accepted before/after, events before/after, stalled before, step state, after
    ("phase accepted resets", (1, 2), (10, 15), 2, "ok", 0),
    ("no phase accepted adds one", (1, 1), (10, 13), 1, "ok", 2),
    ("nothing logged at all adds two", (1, 1), (10, 10), 1, "ok", 3),
    ("from zero, nothing logged", (0, 0), (5, 5), 0, "ok", 2),
    ("a timed-out step still counts", (1, 1), (10, 10), 0, "timed_out", 2),
    ("an agent error leaves it alone", (1, 1), (10, 10), 1, "did_not_start", 1),
]


@pytest.mark.parametrize("name, accepted, events, stalled, step_state, expected", STALL,
                         ids=[row[0] for row in STALL])
def test_stall_counter(name, accepted, events, stalled, step_state, expected) -> None:
    ledger = replace(Ledger(caps=FAR), stalled_steps=stalled)
    before = state(accepted=accepted[0], event_count=events[0])
    after = state(accepted=accepted[1], event_count=events[1])
    assert one_step(ledger, before, after, outcome(state=step_state)).stalled_steps == expected


def test_after_step_keeps_the_highest_failed_review_count_per_phase() -> None:
    ledger = replace(Ledger(caps=FAR), failed_reviews={"P1": 2, "P2": 1})
    after = state(failed_reviews={"P1": 1, "P2": 2, "P3": 1})
    ledger = one_step(ledger, state(), after, outcome())
    assert ledger.failed_reviews == {"P1": 2, "P2": 2, "P3": 1}


def test_closing_with_an_outcome_adds_its_figures_and_leaves_the_counts_alone() -> None:
    # The first half of after_step: what the step used, known before the goal is read.
    ledger = replace(started(Ledger(caps=Caps(money_usd=5.0, tokens=50_000))),
                     stalled_steps=2, failed_reviews={"P2": 1})
    closed = close_with_outcome(ledger, outcome(cost_usd=1.5, tokens=700, seconds=42.0,
                                                session_id="S-real", detail="note"))
    assert (closed.spent_usd, closed.tokens_used, closed.active_seconds) == (1.5, 700, 42.0)
    assert (closed.open_step(), closed.records[-1].result) == (None, "ok")
    assert (closed.records[-1].session_id, closed.records[-1].detail) == ("S-real", "note")
    assert (closed.stalled_steps, closed.failed_reviews) == (2, {"P2": 1})


@pytest.mark.parametrize("name, accepted, events, stalled, step_state, expected", STALL,
                         ids=[row[0] for row in STALL])
def test_after_step_is_the_close_then_the_count(name, accepted, events, stalled, step_state,
                                                expected) -> None:
    ledger = started(replace(Ledger(caps=FAR), stalled_steps=stalled, failed_reviews={"P1": 3}))
    before = state(accepted=accepted[0], event_count=events[0])
    after = state(accepted=accepted[1], event_count=events[1], failed_reviews={"P2": 2})
    ended = outcome(state=step_state)
    halves = count_progress(close_with_outcome(ledger, ended), before, after, ended)
    assert halves == after_step(ledger, before, after, ended)
    assert (halves.stalled_steps, halves.failed_reviews) == (expected, {"P1": 3, "P2": 2})


# --- What a session has been charged, for a step that resumes it ----------------------------


def steps_of(*closes: dict, caps: Caps = Caps(money_usd=5.0, tokens=50_000)) -> Ledger:
    """A ledger whose steps each start under the session named and close as given."""
    ledger = Ledger(caps=caps)
    for n, close in enumerate(closes, start=1):
        close = dict(close)
        ledger = started(ledger, n, session_id=close.pop("session", "S-ask"))
        if close.pop("interrupted", False):
            ledger = charge_interrupted(ledger)
        else:
            ledger = close_step(ledger, result="ok", seconds=10.0, **close)
    return ledger


SPEND = [
    # name, the steps, money caps, expected (money, tokens)
    ("one step that reported its figures", [dict(cost_usd=0.11, tokens=900)], (0.11, 900)),
    ("its steps added up, other sessions left out",
     [dict(cost_usd=0.11, tokens=900), dict(session="S-other", cost_usd=0.3, tokens=5),
      dict(cost_usd=0.07, tokens=400)], (0.18, 1300)),
    ("one step cut off by a crash: neither known", [dict(cost_usd=0.11, tokens=900),
                                                    dict(interrupted=True)], (None, None)),
    ("money not reported: charged its allotment", [dict(cost_usd=None, tokens=900)],
     (None, 900)),
    ("tokens not reported: charged their allotment", [dict(cost_usd=0.11, tokens=None)],
     (0.11, None)),
    ("a figure equal to its allotment counts as unknown (it can only charge more)",
     [dict(cost_usd=0.5, tokens=2000)], (None, None)),
    ("a step that never began cost nothing, and that is known",
     [dict(cost_usd=0.11, tokens=900), dict(cost_usd=0.0, tokens=0)], (0.11, 900)),
    ("no step under that session", [dict(session="S-other", cost_usd=0.3, tokens=5)],
     (None, None)),
]


@pytest.mark.parametrize("name, closes, expected", SPEND, ids=[row[0] for row in SPEND])
def test_what_a_session_was_charged(name: str, closes: list[dict], expected: tuple) -> None:
    usd, tokens = session_spend(steps_of(*closes), "S-ask")
    assert (usd if usd is None else round(usd, 9), tokens) == expected


def test_tokens_with_no_token_cap_are_known_when_reported() -> None:
    ledger = steps_of(dict(cost_usd=0.11, tokens=900), dict(cost_usd=0.07, tokens=None),
                      caps=Caps(money_usd=5.0))
    assert session_spend(ledger, "S-ask") == (0.18, None)
    assert session_spend(steps_of(dict(cost_usd=0.11, tokens=900), caps=Caps(money_usd=5.0)),
                         "S-ask") == (0.11, 900)


def test_an_open_step_is_not_counted() -> None:
    ledger = started(steps_of(dict(cost_usd=0.11, tokens=900)), 2, session_id="S-ask")
    assert session_spend(ledger, "S-ask") == (0.11, 900)


# --- Saving and loading -------------------------------------------------------------------


def a_run() -> Ledger:
    ledger = Ledger(caps=Caps(money_usd=5.0, tokens=50_000, active_hours=2.0, step_minutes=20,
                              max_steps=10, max_failed_reviews=3, max_stalled_steps=3))
    ledger = one_step(ledger, state(accepted=0, event_count=3),
                      state(accepted=1, event_count=9, failed_reviews={"P1": 1}),
                      outcome(cost_usd=0.11, tokens=900, seconds=31.5))
    ledger = one_step(ledger, state(accepted=1, event_count=9), state(accepted=1, event_count=9),
                      outcome(cost_usd=0.07, tokens=400, seconds=12.0), n=2)
    return replace(ledger, asking_session_id="S-1", log_start=7, stop_reason="stopped by you")


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "r1" / "run.json"
    save_ledger(a_run(), path)
    assert load_ledger(path) == a_run()
    assert from_json(to_json(a_run())) == a_run()
    assert (load_ledger(path).log_start, load_ledger(path).stop_reason) == (7, "stopped by you")


def test_a_step_stopped_at_its_token_allotment_is_not_an_error_nor_your_stop() -> None:
    hit = outcome(state="tokens_hit", cost_usd=None, tokens=None)
    ledger = one_step(Ledger(caps=Caps(money_usd=5.0, tokens=5000)), state(), state(), hit)
    assert (ledger.tokens_used, ledger.spent_usd) == (2000, 0.5)  # charged its allotment
    assert decide(ledger, state(), False, hit).kind == "continue"


def test_the_group_a_step_left_running_is_saved_and_read_back() -> None:
    ledger = one_step(Ledger(caps=FAR), state(), state(), outcome(left_running=4242))
    assert [record.left_running for record in from_json(to_json(ledger)).records] == [4242]


def test_a_step_that_left_nothing_running_writes_no_key_an_older_goals_would_refuse() -> None:
    text = to_json(a_run())
    assert ["left_running" in record for record in json.loads(text)["records"]] == [False, False]
    assert from_json(text) == a_run()  # so is a ledger written before the key: it has none


def test_a_new_ledger_begins_at_the_start_of_the_log() -> None:
    assert Ledger(caps=Caps(money_usd=5.0)).log_start == 0


@pytest.mark.parametrize("bad", [-1, True, 1.5, "7", None],
                         ids=["negative", "bool", "fraction", "text", "none"])
def test_a_ledger_in_memory_refuses_a_log_start_that_is_not_a_place_in_a_log(bad) -> None:
    with pytest.raises(ValueError, match="log_start"):
        Ledger(caps=Caps(money_usd=5.0), log_start=bad)


def test_the_json_form_is_deterministic(tmp_path: Path) -> None:
    first, second = a_run(), a_run()
    assert to_json(first) == to_json(second)
    save_ledger(first, tmp_path / "a.json")
    save_ledger(second, tmp_path / "b.json")
    assert (tmp_path / "a.json").read_bytes() == (tmp_path / "b.json").read_bytes()
    text = to_json(first)
    assert text == json.dumps(json.loads(text), sort_keys=True, indent=2) + "\n"


def test_decide_gives_the_same_decision_twice() -> None:
    for now_state in (state(), state(waiting_on="you"), state(complete=True)):
        assert decide(a_run(), now_state, False) == decide(a_run(), now_state, False)


def test_a_crash_during_save_leaves_the_old_ledger(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "run.json"
    old = a_run()
    save_ledger(old, path)

    def crash(src, dst):
        raise OSError("power cut")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError, match="power cut"):
        save_ledger(replace(old, stalled_steps=9), path)
    monkeypatch.undo()
    assert load_ledger(path) == old
    assert sorted(p.name for p in tmp_path.iterdir()) == ["run.json"]


def test_a_leftover_temp_file_does_not_break_load(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    old = a_run()
    save_ledger(old, path)
    # A kill between writing the temp file and renaming it leaves a half-written one behind.
    (tmp_path / ".run.json.k3x9.tmp").write_text(to_json(old)[:40])
    assert load_ledger(path) == old
    newer = replace(old, stalled_steps=1)
    save_ledger(newer, path)
    assert load_ledger(path) == newer


def test_a_ledger_with_unknown_keys_is_refused() -> None:
    data = json.loads(to_json(a_run()))
    data["surprise"] = 1
    with pytest.raises(ValueError, match="not a run ledger"):
        from_json(json.dumps(data))


DAMAGE = [
    ("a ledger key missing", lambda d: d.pop("stalled_steps")),
    ("a caps key missing", lambda d: d["caps"].pop("money_usd")),
    ("a record key missing", lambda d: d["records"][0].pop("detail")),
    ("a record key unknown", lambda d: d["records"][0].update(extra=1)),
    ("steps a string", lambda d: d.update(steps="2")),
    ("stalled steps a bool", lambda d: d.update(stalled_steps=True)),
    ("stalled steps negative", lambda d: d.update(stalled_steps=-1)),
    ("stalled steps a fraction", lambda d: d.update(stalled_steps=1.5)),
    ("failed reviews a list", lambda d: d.update(failed_reviews=[["P1", 1]])),
    ("failed reviews negative", lambda d: d.update(failed_reviews={"P1": -1})),
    ("failed reviews a bool", lambda d: d.update(failed_reviews={"P1": True})),
    ("log start missing", lambda d: d.pop("log_start")),
    ("log start negative", lambda d: d.update(log_start=-1)),
    ("log start a bool", lambda d: d.update(log_start=True)),
    ("log start a fraction", lambda d: d.update(log_start=7.5)),
    ("log start a string", lambda d: d.update(log_start="7")),
    ("log start null", lambda d: d.update(log_start=None)),
    ("records out of order", lambda d: d["records"].reverse()),
    ("records numbered from 0", lambda d: [r.update(number=r["number"] - 1)
                                           for r in d["records"]]),
    ("steps not the record count", lambda d: d.update(steps=3)),
    ("an open record before the last", lambda d: d["records"][0].update(result=None)),
    ("no money allotment under a money cap",
     lambda d: d["records"][0].update(allotment_usd=None)),
    ("a negative money allotment", lambda d: d["records"][0].update(allotment_usd=-1.0)),
    ("no token allotment under a token cap",
     lambda d: d["records"][1].update(allotment_tokens=None)),
]


@pytest.mark.parametrize("name, damage", DAMAGE, ids=[row[0] for row in DAMAGE])
def test_a_damaged_ledger_does_not_load(name: str, damage, tmp_path: Path) -> None:
    data = json.loads(to_json(a_run()))
    damage(data)
    path = tmp_path / "run.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="not a run ledger"):
        load_ledger(path)


def test_the_saved_file_is_private_to_its_owner(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    save_ledger(a_run(), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_symlink_at_the_path_is_replaced_not_followed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("keep me")
    path = tmp_path / "run.json"
    path.symlink_to(elsewhere)
    save_ledger(a_run(), path)
    assert not path.is_symlink()
    assert elsewhere.read_text() == "keep me"
    assert load_ledger(path) == a_run()


def test_save_syncs_the_folder_after_the_rename(tmp_path: Path, monkeypatch) -> None:
    synced: list[bool] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    save_ledger(a_run(), tmp_path / "run.json")
    assert synced == [False, True]  # the file, then its folder


def test_a_folder_that_cannot_be_synced_does_not_fail_the_save(tmp_path: Path,
                                                               monkeypatch) -> None:
    real = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("folders cannot be synced here")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    save_ledger(a_run(), tmp_path / "run.json")
    assert load_ledger(tmp_path / "run.json") == a_run()
