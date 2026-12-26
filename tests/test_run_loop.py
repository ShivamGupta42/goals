"""Tests for the unattended run's loop: goals.run_loop.

Real goals in temp folders, with GOALS_HOME a temp folder too (see conftest.py). The
agent is a scripted fake: no model, no agent process, no network. Its steps may call
the engine on the temp goal (record a decision, ask the person, fail a review, accept
a phase), so the loop reads real events. One test starts a small Python process that
runs the loop and dies mid-step.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from goals import run_loop as loop_module
from goals.agent_hooks import RUNNER_STEP_ENV as HOOK_RUNNER_STEP_ENV
from goals.agent_hooks import MAX_USER_MESSAGE_CHARS, record_user_prompt
from goals.checkpoints import reply_as_recorded
from goals.checkpoint_workflows import record_checkpoint, waive_checkpoint
from goals.decision_workflows import record_decision
from goals.gates import UNATTENDED_ENV
from goals.handoff import REPLY_HOOK_ACTOR
from goals.models import (
    CheckpointKind,
    CheckpointStatus,
    DecisionOption,
    Event,
    EventType,
    Evidence,
    GoalSnapshot,
    GoalStatus,
    UserMessage,
    Verification,
    WorktreeLease,
    utc_now,
)
from goals.models import Decision as Question
from goals.phase_workflows import (
    accept_phase,
    record_phase_evidence,
    review_phase_workflow,
    verify_phase_workflow,
)
from goals.run_loop import (
    IN_RUN_ENV,
    LEDGER_NAME,
    NEXT_PROMPT,
    REPLY_NOTE,
    REPLY_QUOTE_CHARS,
    TRIPPED,
    WAITING_NAME,
    RUNNER_STEP_ENV,
    RUNS_FOLDER,
    RunResult,
    StepRequest,
    check_reply,
    run_loop,
)
from goals.run_state import event_offset, read_run_state
from goals.runner.decide import StepOutcome
from goals.runner.ledger import Caps, Ledger, load_ledger, save_ledger
from goals.runner.lock import LOCK_NAME, read_lock
from goals.runner.stop import STOP_NAME, request_stop
from goals.runtime import (
    accepted_unrechecked,
    append_event,
    build_relabel_check,
    claim_worktree,
    create_goal,
    default_phases,
    load_active_snapshot,
    run_gate,
)
from goals.storage import EventStore, GoalsError

#: Written out here, not read from the code, so a change there must change the tests too.
DONE, NEEDS_YOU, CAP_HIT, STUCK, ERROR, STOPPED = 0, 2, 3, 4, 5, 130
#: A money cap far above anything a test spends, for tests about something else.
MONEY = Caps(money_usd=10.0)
#: The folder holding the `goals` package, for the child process.
SRC = Path(loop_module.__file__).resolve().parents[1]
UNATTENDED = "GOALS_UNATTENDED"


@pytest.fixture(autouse=True)
def _unattended(monkeypatch) -> None:
    """The loop starts only where GOALS_UNATTENDED is set, as the command will set it.

    conftest.py removes it for every test; this file puts it back. The child process
    of the crash test inherits it.
    """
    monkeypatch.setenv(UNATTENDED, "1")


# --- Goals in temp folders ------------------------------------------------------------------


def project(base: Path, name: str = "project") -> Path:
    """A plain folder (not a git repo) holding one fresh goal, worked in place."""
    folder = base / name
    folder.mkdir(parents=True)
    create_goal("ship it", folder, workspace="in_place")
    return folder


def git_project(base: Path, name: str = "repo") -> Path:
    """A git repo on branch `feature` holding one fresh goal, worked in place."""
    folder = base / name
    folder.mkdir(parents=True)
    for cmd in (["git", "init", "-q", "-b", "feature"], ["git", "config", "user.email", "t@e.com"],
                ["git", "config", "user.name", "T"]):
        subprocess.run(cmd, cwd=folder, check=True)
    (folder / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "-A"], cwd=folder, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=folder, check=True)
    create_goal("ship it", folder, workspace="in_place")
    return folder


def goal_dir(folder: Path, goal_id: str = "ship-it") -> Path:
    return folder / ".agent-workflow" / "goals" / goal_id


def runs(folder: Path) -> Path:
    return goal_dir(folder) / RUNS_FOLDER


def ledger_file(folder: Path, run_id: str = "r1") -> Path:
    return runs(folder) / run_id / LEDGER_NAME


def add_goal(folder: Path, goal_id: str, *, last_updated: str | None = None) -> Path:
    """Write a second goal into `folder`'s goals folder, as an older Goals or a hand copy might."""
    snapshot = GoalSnapshot(
        goal_id=goal_id, objective=f"goal {goal_id}", status=GoalStatus.ACTIVE,
        topology=WorktreeLease(base_repo=str(folder), base_branch="", worktree_path=str(folder),
                               branch=""),
        phases=default_phases(goal_id), current_phase="P1",
        last_updated=last_updated or utc_now(),
    )
    path = goal_dir(folder, goal_id)
    EventStore(path).append(Event(goal_id=goal_id, event_type=EventType.GOAL_CREATED,
                                  payload={"snapshot": snapshot.model_dump()}))
    return path


def files(*roots: Path) -> dict[str, str]:
    """Every file under the roots with a hash of its bytes, so any write shows up."""
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for root in roots for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink()}


# --- What the fake agent does on the goal (real engine calls) -------------------------------


def current_phase(folder: Path) -> str:
    return load_active_snapshot(folder).current_phase


def pass_the_current_review(folder: Path) -> str:
    """Evidence with a passing check, verify, review; returns the phase's id.

    The check tests a real file: unattended, a check that always passes (`true`) does
    not count.
    """
    snapshot = load_active_snapshot(folder)
    phase = next(p for p in snapshot.phases if p.phase_id == snapshot.current_phase)
    checks = [Verification(covers=f"{phase.phase_id}.C{n}", kind="auto",
                           command="test -f README.md")
              for n in range(1, len(phase.acceptance_criteria) + 1)]
    record_phase_evidence(folder, phase.phase_id,
                          Evidence(acceptance_met=["done"], verifications=checks))
    verify_phase_workflow(folder, phase.phase_id)
    assert review_phase_workflow(folder, phase.phase_id).verdict == "pass"
    return phase.phase_id


def accept_current_phase(folder: Path) -> None:
    """One phase done for real. Unattended, the first one needs the person's yes on record
    (`the_person_said_yes`)."""
    accept_phase(folder, pass_the_current_review(folder))


def ask_the_person(folder: Path) -> None:
    record_checkpoint(folder, current_phase(folder), "alignment",
                      kind=CheckpointKind.UNDERSTANDING, status=CheckpointStatus.NEEDS_USER)


def ask_a_blocking_decision(folder: Path) -> None:
    question = Question(title="Which store?", plain_summary="Pick where data lives.",
                        why_it_matters="It is hard to change later.", recommendation="sqlite",
                        options=[DecisionOption(label="sqlite", explanation="one file")],
                        priority="blocking")
    append_event(folder, Event(goal_id="ship-it", event_type=EventType.DECISION_REQUESTED,
                               payload={"decision": question.model_dump()}))


def decide_something(folder: Path) -> None:
    """Real work that accepts no phase."""
    record_decision(folder, question="Which store?", choice="sqlite", decided_by="agent")


def fail_a_review(folder: Path) -> None:
    run_gate(folder, current_phase(folder))  # no evidence recorded: the review fails


def the_person_answers(folder: Path) -> None:
    """The person's reply, recorded by the reply hook, closes the question."""
    assert record_user_prompt(folder, "yes, go on") == 1
    waive_checkpoint(folder, current_phase(folder), "alignment", "the person said go on")


def the_person_said_yes(folder: Path) -> None:
    """Before the run, as in an attended first phase: the person's yes is on record, so an
    unattended run may accept the first phase."""
    record_checkpoint(folder, "P1", "confirm-outcome", kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER)
    assert record_user_prompt(folder, "yes, that is what I want") == 1
    reply = load_active_snapshot(folder).user_messages[-1].message_id
    record_checkpoint(folder, "P1", "confirm-outcome", status=CheckpointStatus.PASSED,
                      user_message_id=reply)


# --- The fake agent, the clock and the session ids ------------------------------------------

Action = Callable[[StepRequest], StepOutcome]


class Script:
    """The fake agent: plays one action per step, the last one again and again, and keeps
    every request it was handed."""

    def __init__(self, *actions: Action) -> None:
        self.actions = actions
        self.requests: list[StepRequest] = []

    def __call__(self, request: StepRequest) -> StepOutcome:
        self.requests.append(request)
        return self.actions[min(len(self.requests), len(self.actions)) - 1](request)


def step(do: Callable[[Path], object] | None = None, *, state: str = "ok", cost: float = 0.25,
         tokens: int = 100, seconds: float = 30.0) -> Action:
    """A step that does `do` in the working folder and reports these figures."""

    def act(request: StepRequest) -> StepOutcome:
        if do is not None:
            do(request.folder)
        return StepOutcome(state=state, cost_usd=cost, tokens=tokens, seconds=seconds)

    return act


class Ticker:
    """A stand-in for the clock or the session-id source: the same values every time."""

    def __init__(self, pattern: str) -> None:
        self.pattern, self.count = pattern, 0

    def __call__(self) -> str:
        self.count += 1
        return self.pattern.format(self.count)


def run(folder: Path, agent, *, caps: Caps | None = MONEY, run_id: str = "r1",
        session_ids: str = "S", **options) -> RunResult:
    return run_loop(folder, agent, run_id=run_id, caps=caps,
                    clock=Ticker("2026-12-07T10:00:{:02d}Z"),
                    new_session_id=Ticker(session_ids + "-{}"), **options)


def run_catching_ctrl_c(folder: Path, agent, **options) -> RunResult:
    """`run`, for an agent that raises KeyboardInterrupt. If the loop ever let it out, pytest
    would stop the whole session; this turns that into this one test failing."""
    try:
        return run(folder, agent, **options)
    except KeyboardInterrupt:
        pytest.fail("Ctrl-C in the agent escaped the loop")


# --- A run from start to end ----------------------------------------------------------------


def test_a_goal_driven_phase_by_phase_to_completion_is_done(tmp_path: Path) -> None:
    folder = git_project(tmp_path)
    the_person_said_yes(folder)
    start = event_offset(goal_dir(folder))
    agent = Script(step(accept_current_phase))

    result = run(folder, agent)

    assert (result.exit_code, result.decision.kind) == (DONE, "done")
    ledger = result.ledger
    assert len(agent.requests) == ledger.steps == 4
    assert (ledger.spent_usd, ledger.tokens_used, ledger.active_seconds) == (1.0, 400, 120.0)
    assert ledger.stalled_steps == 0
    assert [r.phase_id for r in ledger.records] == ["P1", "P2", "P3", "P4"]
    assert [r.result for r in ledger.records] == ["ok"] * 4
    assert (ledger.log_start, ledger.stop_reason) == (start, "the goal is complete")
    assert load_ledger(ledger_file(folder)) == ledger == load_ledger(result.ledger_path)
    assert not (runs(folder) / LOCK_NAME).exists()  # given back


def test_each_step_gets_a_fresh_session_its_own_log_folder_and_both_flags(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    environment = dict(os.environ)
    seen_in_this_process = []
    agent = Script(step(lambda f: seen_in_this_process.append(dict(os.environ))))

    result = run(folder, agent, caps=Caps(money_usd=10.0, max_steps=3))

    assert result.exit_code == CAP_HIT
    requests = agent.requests
    assert [r.number for r in requests] == [1, 2, 3]
    assert [r.session_id for r in requests] == ["S-1", "S-2", "S-3"]
    assert [r.session_id for r in result.ledger.records] == ["S-1", "S-2", "S-3"]
    assert [r.prompt for r in requests] == ["/goals:next"] * 3 == [NEXT_PROMPT] * 3
    assert all(r.folder == folder for r in requests)
    assert all(r.env == {"GOALS_RUNNER_STEP": "1", "GOALS_IN_RUN": "1", "GOALS_UNATTENDED": "1"}
               for r in requests)
    # Handed to the agent; the loop never changes its own environment.
    assert seen_in_this_process == [environment] * 3 and dict(os.environ) == environment
    assert RUNNER_STEP_ENV not in environment and IN_RUN_ENV not in environment
    assert [r.log_folder for r in requests] == [
        runs(folder) / "r1" / f"step-{n:04d}" for n in (1, 2, 3)]
    assert all(r.log_folder.is_dir() for r in requests)
    assert all(r.seconds is None for r in requests)  # no step_minutes, no step clock


def test_the_runner_flag_is_the_reply_hooks_own_name() -> None:
    assert RUNNER_STEP_ENV == HOOK_RUNNER_STEP_ENV
    assert UNATTENDED_ENV == UNATTENDED
    # The guard against a run inside a run is its own variable: a reply step drops the
    # reply hook's one, never this.
    assert IN_RUN_ENV == "GOALS_IN_RUN" != RUNNER_STEP_ENV


def test_a_run_is_refused_unless_the_unattended_setting_is_set_here(tmp_path: Path,
                                                                    monkeypatch) -> None:
    # The loop reads the goal between steps; its agents read it unattended. Both must read
    # it the same way, so the loop does not start in an attended process, and it does not
    # set the setting itself: the caller does.
    folder = project(tmp_path)
    before = files(folder)
    monkeypatch.delenv(UNATTENDED)
    agent = Script(step())

    result = run(folder, agent)

    assert (result.exit_code, result.decision.kind, result.ledger) == (ERROR, "agent_error", None)
    assert result.decision.reason.startswith("the run did not start: ")
    assert "GOALS_UNATTENDED" in result.decision.reason
    assert agent.requests == [] and files(folder) == before
    assert not runs(folder).exists() and UNATTENDED not in os.environ


def test_the_setting_changes_what_the_engine_accepts_not_who_the_goal_waits_on(
        tmp_path: Path, monkeypatch) -> None:
    # A goal whose first phase has no yes from the person on record. Read with the setting
    # (as the loop does) and without it, the goal waits on the same one at every point:
    # the setting only shows when the agent tries to accept the first phase.
    folder = git_project(tmp_path)

    def both_ways() -> tuple:
        monkeypatch.delenv(UNATTENDED)
        attended = read_run_state(goal_dir(folder))
        monkeypatch.setenv(UNATTENDED, "1")
        return attended, read_run_state(goal_dir(folder))

    seen = [both_ways()]  # a fresh goal
    fail_a_review(folder)
    seen.append(both_ways())
    pass_the_current_review(folder)  # evidence and a passing review, but no yes
    seen.append(both_ways())
    with pytest.raises(GoalsError, match="GOALS_UNATTENDED is set, so P1 can't be accepted"):
        accept_phase(folder, "P1")
    seen.append(both_ways())
    ask_the_person(folder)
    seen.append(both_ways())

    assert [(a.waiting_on, u.waiting_on) for a, u in seen] == (
        [("agent", "agent")] * 4 + [("you", "you")])
    assert all(attended == unattended for attended, unattended in seen)


def test_the_first_step_a_start_runs_can_get_another_prompt(tmp_path: Path) -> None:
    folder = project(tmp_path)
    agent = Script(step(decide_something))
    run(folder, agent, caps=Caps(money_usd=10.0, max_steps=2), first_prompt="/goals:create x")
    assert [r.prompt for r in agent.requests] == ["/goals:create x", NEXT_PROMPT]


def test_the_step_is_saved_before_the_agent_runs(tmp_path: Path) -> None:
    folder = project(tmp_path)
    seen = []

    def look(request: StepRequest) -> StepOutcome:
        seen.append(load_ledger(ledger_file(folder)).open_step())
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0)

    run(folder, look, caps=Caps(money_usd=10.0, max_steps=1))
    assert (seen[0].number, seen[0].session_id, seen[0].allotment_usd, seen[0].result) == (
        1, "S-1", 10.0, None)


def test_the_loop_writes_only_in_the_goals_runs_folder(tmp_path: Path) -> None:
    folder = git_project(tmp_path)
    home = Path(os.environ["GOALS_HOME"])
    before = files(folder, home)

    run(folder, Script(step()), caps=Caps(money_usd=10.0, max_steps=2))  # the agent does nothing

    after = files(folder, home)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    assert changed and all(Path(path).is_relative_to(runs(folder)) for path in changed), changed


def test_reviews_failed_before_the_run_began_do_not_stop_it(tmp_path: Path) -> None:
    folder = project(tmp_path)
    fail_a_review(folder)
    fail_a_review(folder)  # two failed reviews before any run: at the cap below
    caps = Caps(money_usd=10.0, max_failed_reviews=2, max_steps=2)

    agent = Script(step(decide_something))
    result = run(folder, agent, caps=caps)
    assert (result.exit_code, len(agent.requests)) == (CAP_HIT, 2)  # the step cap, not stuck
    assert (result.ledger.log_start, result.ledger.failed_reviews) == (3, {})

    failing = Script(step(fail_a_review))
    second = run(folder, failing, caps=replace(caps, max_steps=None), run_id="r2")
    assert (second.exit_code, len(failing.requests)) == (STUCK, 2)
    assert second.ledger.failed_reviews == {"P1": 2}  # its own two, not four


# --- Allotments and the step clock ----------------------------------------------------------

ALLOTMENTS = [
    ("money: all that is left under the cap", Caps(money_usd=1.0), {},
     [1.0, 0.75, 0.5, 0.25], [None] * 4),
    ("tokens: all that is left under the cap", Caps(tokens=400), {},
     [None] * 4, [400, 300, 200, 100]),
    ("an explicit share, cut to what is left", Caps(money_usd=1.0), {"allotment_usd": 0.4},
     [0.4, 0.4, 0.4, 0.25], [None] * 4),
    ("an explicit share of a kind with no cap", Caps(tokens=400), {"allotment_usd": 0.5},
     [0.5] * 4, [400, 300, 200, 100]),
]


@pytest.mark.parametrize("name, caps, options, usd, tokens", ALLOTMENTS,
                         ids=[row[0] for row in ALLOTMENTS])
def test_a_steps_allotment(tmp_path: Path, name: str, caps: Caps, options: dict, usd: list,
                           tokens: list) -> None:
    agent = Script(step(cost=0.25, tokens=100))
    result = run(project(tmp_path), agent, caps=caps, **options)
    assert result.exit_code == CAP_HIT
    assert [r.allotment_usd for r in agent.requests] == usd
    assert [r.allotment_tokens for r in agent.requests] == tokens
    assert [r.allotment_usd for r in result.ledger.records] == usd


@pytest.mark.parametrize("options", [
    {"allotment_usd": 0}, {"allotment_usd": -1.0}, {"allotment_usd": float("nan")},
    {"allotment_usd": float("inf")}, {"allotment_usd": True}, {"allotment_usd": "0.5"},
    {"allotment_tokens": 0}, {"allotment_tokens": 1.5},
], ids=["zero", "negative", "nan", "infinite", "bool", "text", "zero tokens", "part tokens"])
def test_an_explicit_allotment_must_be_a_number_above_zero(tmp_path: Path, options: dict) -> None:
    folder = project(tmp_path)
    agent = Script(step())
    result = run(folder, agent, **options)
    assert (result.exit_code, result.ledger, agent.requests) == (ERROR, None, [])
    assert "allotment" in result.decision.reason
    assert not runs(folder).exists()


def test_the_step_clock_is_step_minutes_cut_to_the_active_time_left(tmp_path: Path) -> None:
    agent = Script(step(seconds=300.0))
    result = run(project(tmp_path), agent,
                 caps=Caps(money_usd=10.0, active_hours=0.25, step_minutes=6))
    assert [r.seconds for r in agent.requests] == [360.0, 360.0, 300.0]
    assert (result.exit_code, result.ledger.active_seconds) == (CAP_HIT, 900.0)


# --- Each cap ends the run, with exact totals -----------------------------------------------

# Each step costs $0.25, 100 tokens and 30 s unless the row says otherwise. A step that
# does nothing adds 2 to the stall count; one that does work but accepts no phase adds 1.
CAPS = [
    # name, caps, step, exit, reason words, then steps, $, tokens, seconds, stalls, reviews
    ("money", Caps(money_usd=1.0), step(), CAP_HIT, "money $1.00 of $1.00",
     (4, 1.0, 400, 120.0, 8, {})),
    ("tokens", Caps(tokens=1000), step(tokens=250), CAP_HIT, "tokens 1000 of 1000",
     (4, 1.0, 1000, 120.0, 8, {})),
    ("steps", Caps(money_usd=10.0, max_steps=3), step(), CAP_HIT, "steps 3 of 3",
     (3, 0.75, 300, 90.0, 6, {})),
    ("active hours", Caps(money_usd=10.0, active_hours=0.25, step_minutes=6),
     step(seconds=300.0), CAP_HIT, "active time 0.25 h of 0.25 h",
     (3, 0.75, 300, 900.0, 6, {})),
    ("failed reviews", Caps(money_usd=10.0, max_failed_reviews=2), step(fail_a_review), STUCK,
     "phase P1 has failed its review 2 times", (2, 0.5, 200, 60.0, 2, {"P1": 2})),
    ("stall limit", Caps(money_usd=10.0, max_stalled_steps=3), step(), STUCK,
     "stall count 4 reached its cap of 3", (2, 0.5, 200, 60.0, 4, {})),
]


@pytest.mark.parametrize("name, caps, action, code, words, totals", CAPS,
                         ids=[row[0] for row in CAPS])
def test_each_cap_ends_the_run_with_exact_totals(tmp_path: Path, name: str, caps: Caps,
                                                 action: Action, code: int, words: str,
                                                 totals: tuple) -> None:
    folder = project(tmp_path)
    agent = Script(action)
    result = run(folder, agent, caps=caps)
    ledger = result.ledger
    assert result.exit_code == code
    assert words in result.decision.reason
    assert (ledger.steps, ledger.spent_usd, ledger.tokens_used, ledger.active_seconds,
            ledger.stalled_steps, ledger.failed_reviews) == totals
    assert len(agent.requests) == ledger.steps
    assert load_ledger(ledger_file(folder)) == ledger


# --- Waiting on the person, and agent errors ------------------------------------------------

ASKS = [("a question for the person", ask_the_person),
        ("a blocking decision", ask_a_blocking_decision)]


@pytest.mark.parametrize("name, ask", ASKS, ids=[row[0] for row in ASKS])
def test_a_goal_waiting_on_the_person_needs_you_and_is_not_stuck(tmp_path: Path, name: str,
                                                                 ask) -> None:
    agent = Script(step(ask))
    result = run(project(tmp_path), agent, caps=Caps(money_usd=10.0, max_stalled_steps=1))
    assert (result.exit_code, result.decision.kind, len(agent.requests)) == (
        NEEDS_YOU, "needs_you", 1)
    assert result.ledger.stalled_steps >= 1  # enough to be stuck: the person comes first


def test_reviews_that_wait_on_an_accepted_phases_question_are_not_failed_ones(
    tmp_path: Path,
) -> None:
    def ask_on_p2_and_review_p4(folder: Path) -> None:
        record_checkpoint(folder, "P2", "ask-first", kind=CheckpointKind.APPROVAL,
                          status=CheckpointStatus.NEEDS_USER)
        for _ in range(3):
            assert run_gate(folder, "P4").verdict == "needs_human"

    folder = project(tmp_path)
    (folder / "README.md").write_text("# demo\n")
    the_person_said_yes(folder)
    for _ in range(3):
        accept_current_phase(folder)
    pass_the_current_review(folder)
    result = run(folder, Script(step(ask_on_p2_and_review_p4)),
                 caps=Caps(money_usd=10.0, max_failed_reviews=1))
    assert (result.exit_code, result.decision.kind) == (NEEDS_YOU, "needs_you")
    assert result.ledger.failed_reviews == {}  # so the run can go on after the answer


@pytest.mark.parametrize("bad", ["did_not_start", "error", "plugin_missing", "hooks_missing",
                                 "crashed"])
def test_a_step_ending_in_an_error_state_ends_the_run_before_more_work(tmp_path: Path,
                                                                      bad: str) -> None:
    agent = Script(step(state=bad, cost=0.05, tokens=10))
    result = run(project(tmp_path), agent)
    assert (result.exit_code, result.decision.kind, len(agent.requests)) == (
        ERROR, "agent_error", 1)
    assert repr(bad) in result.decision.reason
    assert (result.ledger.steps, result.ledger.spent_usd, result.ledger.records[0].result) == (
        1, 0.05, bad)


def test_an_agent_that_raises_ends_the_run_and_its_step_is_charged_at_the_next_start(
        tmp_path: Path) -> None:
    folder = project(tmp_path)

    def broken(request: StepRequest) -> StepOutcome:
        raise RuntimeError("adapter bug")

    result = run(folder, broken, caps=Caps(money_usd=2.0))

    assert (result.exit_code, result.decision.kind) == (ERROR, "agent_error")
    assert "RuntimeError: adapter bug" in result.decision.reason
    saved = load_ledger(ledger_file(folder))
    assert saved == result.ledger and saved.stop_reason == result.decision.reason
    assert (saved.open_step().number, saved.open_step().allotment_usd) == (1, 2.0)

    again = Script(step())
    resumed = run(folder, again, caps=None)
    # Charged all that was left, the step uses up the cap: the run ends at once.
    assert (resumed.exit_code, again.requests) == (CAP_HIT, [])
    assert (resumed.ledger.spent_usd, [r.result for r in resumed.ledger.records]) == (
        2.0, ["interrupted"])


def test_the_group_a_step_left_running_is_saved_with_the_step(tmp_path: Path) -> None:
    folder = project(tmp_path)
    left = StepOutcome(state="error", cost_usd=0.1, tokens=1, seconds=1.0, left_running=4242)
    run(folder, lambda request: left)
    assert [r.left_running for r in load_ledger(ledger_file(folder)).records] == [4242]


def test_an_agent_that_returns_no_outcome_is_treated_like_one_that_raised(tmp_path: Path) -> None:
    folder = project(tmp_path)
    result = run(folder, lambda request: None)
    assert result.exit_code == ERROR and "not a StepOutcome" in result.decision.reason
    assert load_ledger(ledger_file(folder)).open_step() is not None


BAD_OUTCOMES = [
    # what is wrong, the outcome's fields, the field named in the reason
    ("a state that is none", {"state": None}, "state"),
    ("a state that is a list", {"state": ["ok"]}, "state"),
    ("a state that is a number", {"state": 3}, "state"),
    ("a detail that is bytes", {"detail": b"bytes"}, "detail"),
    ("a session id that is not text", {"session_id": uuid.UUID(int=1)}, "session_id"),
    ("tokens too big for any number", {"tokens": 10**400}, "tokens"),
    ("tokens that are not whole", {"tokens": 100.5}, "tokens"),
    ("tokens that are a bool", {"tokens": True}, "tokens"),
    ("a cost too big for any number", {"cost_usd": 10**400}, "cost_usd"),
    ("seconds too big for any number", {"seconds": 10**400}, "seconds"),
    ("a group that is text", {"left_running": "4242"}, "left_running"),
    ("a group too big for any number", {"left_running": 10**400}, "left_running"),
]


@pytest.mark.parametrize("name, changes, field_name", BAD_OUTCOMES,
                         ids=[row[0] for row in BAD_OUTCOMES])
def test_an_outcome_with_a_bad_field_is_treated_like_an_agent_that_raised(
        tmp_path: Path, name: str, changes: dict, field_name: str) -> None:
    # Its figures are not trusted, and some could not even be saved: the step stays open,
    # is charged its whole allotment at the next start, and is never also charged what
    # the outcome said.
    folder = project(tmp_path)
    odd = StepOutcome(**{"state": "ok", "cost_usd": 0.4, "tokens": 1, "seconds": 1.0,
                         **changes})
    result = run(folder, lambda request: odd, caps=Caps(money_usd=5.0), allotment_usd=1.0)
    assert result.exit_code == ERROR and f"outcome's {field_name}" in result.decision.reason
    assert len(result.decision.reason) < 300  # a plain reason, not a 400-digit number
    saved = load_ledger(ledger_file(folder))
    assert (saved.open_step().number, saved.spent_usd) == (1, 0.0)

    resumed = run(folder, Script(step(ask_the_person, cost=0.1)), caps=None, allotment_usd=1.0,
                  session_ids="R")
    assert [r.cost_usd for r in resumed.ledger.records] == [1.0, 0.1]
    assert resumed.ledger.spent_usd == pytest.approx(1.1)


def test_ctrl_c_in_a_step_ends_the_run_as_stopped_and_leaves_the_step_open(tmp_path: Path) -> None:
    folder = project(tmp_path)

    def interrupted(request: StepRequest) -> StepOutcome:
        decide_something(request.folder)
        raise KeyboardInterrupt

    result = run_catching_ctrl_c(folder, interrupted, caps=Caps(money_usd=5.0),
                                 allotment_usd=1.0)

    assert (result.exit_code, result.decision.kind) == (STOPPED, "stopped")
    assert "interrupted" in result.decision.reason
    assert "step 1 is left open" in result.decision.reason
    saved = load_ledger(ledger_file(folder))
    assert saved == result.ledger and saved.stop_reason == result.decision.reason
    assert saved.open_step().number == 1
    assert not (runs(folder) / LOCK_NAME).exists()

    resumed = run(folder, Script(step(ask_the_person, cost=0.1)), caps=None, allotment_usd=1.0,
                  session_ids="R")
    assert resumed.exit_code == NEEDS_YOU
    assert [(r.result, r.cost_usd) for r in resumed.ledger.records] == [
        ("interrupted", 1.0), ("ok", 0.1)]


def test_an_agent_that_exits_the_process_is_not_caught(tmp_path: Path) -> None:
    folder = project(tmp_path)

    def leaving(request: StepRequest) -> StepOutcome:
        raise SystemExit(3)

    with pytest.raises(SystemExit):
        run(folder, leaving)
    assert load_ledger(ledger_file(folder)).open_step() is not None
    assert not (runs(folder) / LOCK_NAME).exists()  # given back on the way out


@pytest.mark.parametrize("bad", [None, "", 7], ids=["none", "empty", "a number"])
def test_a_session_id_that_is_not_text_ends_the_run_before_the_step_is_recorded(
        tmp_path: Path, bad) -> None:
    folder = project(tmp_path)
    agent = Script(step())
    result = run_loop(folder, agent, run_id="r1", caps=MONEY, clock=Ticker("t{}"),
                      new_session_id=lambda: bad)
    assert (result.exit_code, agent.requests) == (ERROR, [])
    assert "starting step 1: " in result.decision.reason
    assert "session id" in result.decision.reason
    saved = load_ledger(ledger_file(folder))
    assert (saved.steps, saved.records) == (0, ())


@pytest.mark.parametrize("bad", [1.5, None, ""], ids=["a number", "none", "empty"])
def test_a_clock_that_does_not_give_text_stops_the_run_before_the_lock(tmp_path: Path,
                                                                       bad) -> None:
    # The lock records the start time; one that is not text would make the run's own lock
    # unreadable and leave it behind.
    folder = project(tmp_path)
    agent = Script(step())
    result = run_loop(folder, agent, run_id="r1", caps=MONEY, clock=lambda: bad,
                      new_session_id=Ticker("S-{}"))
    assert (result.exit_code, result.ledger, agent.requests) == (ERROR, None, [])
    assert result.decision.reason.startswith("the run did not start: ")
    assert "clock" in result.decision.reason
    assert not runs(folder).exists()  # no lock left behind, no folder made


def test_a_clock_that_stops_giving_text_ends_the_run_before_the_step_is_recorded(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    times = iter(["2026-12-07T10:00:00Z", 1.5])
    agent = Script(step())
    result = run_loop(folder, agent, run_id="r1", caps=MONEY, clock=lambda: next(times),
                      new_session_id=Ticker("S-{}"))
    assert (result.exit_code, agent.requests) == (ERROR, [])
    assert result.decision.reason.startswith("starting step 1: ") and "clock" in \
        result.decision.reason
    assert load_ledger(ledger_file(folder)).steps == 0


def test_a_relative_folder_is_made_absolute_first(tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    monkeypatch.chdir(tmp_path)
    agent = Script(step())
    result = run(Path("project"), agent, caps=Caps(money_usd=10.0, max_steps=1))
    assert result.exit_code == CAP_HIT
    assert agent.requests[0].folder == folder and agent.requests[0].folder.is_absolute()
    assert agent.requests[0].log_folder.is_absolute()


def test_a_goal_folder_gone_just_before_a_step_is_not_made_again(tmp_path: Path,
                                                                 monkeypatch) -> None:
    folder = project(tmp_path)
    gone = tmp_path / "gone"
    real_decide = loop_module.decide

    def decide_then_move(*args, **kwargs):
        decision = real_decide(*args, **kwargs)
        if not gone.exists():
            shutil.move(goal_dir(folder), gone)
        return decision

    monkeypatch.setattr(loop_module, "decide", decide_then_move)
    agent = Script(step())
    result = run(folder, agent)
    assert (result.exit_code, agent.requests) == (ERROR, [])
    assert result.decision.reason.startswith("starting step 1: ")
    assert not goal_dir(folder).exists()


# --- A reply from the person ----------------------------------------------------------------


def asks(monkeypatch) -> Action:
    """A step whose session puts a question to the person. The host exports the session's id
    to its shell, so the engine stamps the question with it (`asked_session`)."""

    def act(request: StepRequest) -> StepOutcome:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", request.session_id)
        ask_the_person(request.folder)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0,
                           session_id=request.session_id)

    return act


def the_hook_records(request: StepRequest) -> None:
    """What the reply hook does in the resumed session: it records the prompt as the person's
    words, tied to the session, unless the step carries GOALS_RUNNER_STEP."""
    if RUNNER_STEP_ENV in request.env:
        return
    assert record_user_prompt(request.folder, request.prompt,
                              session_id=request.resume_session_id) == 1


def hears_and_closes(request: StepRequest) -> StepOutcome:
    the_hook_records(request)
    record_checkpoint(request.folder, current_phase(request.folder), "alignment",
                      status=CheckpointStatus.PASSED)
    return StepOutcome(state="ok", cost_usd=0.1, tokens=50, seconds=20.0,
                       session_id=request.resume_session_id)


def hears_only(request: StepRequest) -> StepOutcome:
    """The reply is recorded, then the session ends before it closes the question."""
    the_hook_records(request)
    return StepOutcome(state="budget_hit", cost_usd=0.1, tokens=50, seconds=20.0,
                       session_id=request.resume_session_id)


def asked_and_waiting(folder: Path, monkeypatch, caps: Caps = MONEY) -> RunResult:
    first = run(folder, Script(asks(monkeypatch)), caps=caps)
    assert first.exit_code == NEEDS_YOU
    return first


def test_a_reply_goes_to_the_session_that_asked_and_the_run_goes_on(tmp_path: Path,
                                                                    monkeypatch) -> None:
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=3))
    agent = Script(hears_and_closes, step(decide_something))

    result = run(folder, agent, caps=None, session_ids="T", reply="yes, that is it")

    assert (result.exit_code, len(agent.requests)) == (CAP_HIT, 2)
    first, then = agent.requests
    # The reply: the person's words to the session that asked, the hook left to record them.
    assert (first.number, first.prompt) == (2, "yes, that is it")
    assert first.resume_session_id == first.session_id == "S-1"
    assert first.env == {"GOALS_IN_RUN": "1", "GOALS_UNATTENDED": "1"}
    assert first.note is None
    assert (first.prior_usd, first.prior_tokens) == (0.25, 100)  # what step 1 was charged
    # Then the run goes on with fresh sessions.
    assert (then.prompt, then.resume_session_id, then.session_id) == (NEXT_PROMPT, None, "T-1")
    assert then.env == {"GOALS_RUNNER_STEP": "1", "GOALS_IN_RUN": "1", "GOALS_UNATTENDED": "1"}
    assert [r.session_id for r in result.ledger.records] == ["S-1", "S-1", "T-1"]
    snapshot = load_active_snapshot(folder)
    assert [m.text for m in snapshot.user_messages] == ["yes, that is it"]


def test_with_no_question_open_a_reply_goes_to_a_fresh_session_with_a_note(
        tmp_path: Path) -> None:
    # The wait comes from a decision: no session asked, the hook records nothing, and the
    # agent records the decision itself.
    folder = project(tmp_path)
    assert run(folder, Script(step(ask_a_blocking_decision)),
               caps=Caps(money_usd=10.0, max_steps=2)).exit_code == NEEDS_YOU
    agent = Script(step(decide_something))

    run(folder, agent, caps=None, session_ids="T", reply="use sqlite",
        allotment_usd=1.0)

    request = agent.requests[0]
    assert (request.prompt, request.resume_session_id, request.session_id) == (
        "use sqlite", None, "T-1")
    assert request.note == REPLY_NOTE == (
        "The message above is the person's reply to the question or decision that `goals "
        "brief` lists as waiting on them. Record their answer with the goals command for that "
        "kind of item, then go on to the next step as `/goals:next` says.")
    assert request.env == {"GOALS_RUNNER_STEP": "1", "GOALS_IN_RUN": "1",
                           "GOALS_UNATTENDED": "1"}
    assert (request.prior_usd, request.prior_tokens) == (None, None)


#: A session id that is no step's of the run: it could be any conversation on the machine.
ELSEWHERE = "9f1e2d3c-0000-4000-8000-00000000beef"


def stop_requested_now(folder: Path) -> None:
    request_stop(runs(folder))


REFUSED_REPLIES = [
    # name, what the first run does, its caps, what happens between, words the reason holds
    ("the goal waits on the agent", step(lambda f: request_stop(runs(f))), MONEY,
     lambda folder, mp: None, "waits on the agent, not on you"),
    ("a cap is reached", "asks", Caps(money_usd=10.0, max_steps=1), lambda folder, mp: None,
     "cap reached"),
    ("the goal is done", step(), Caps(money_usd=10.0, max_steps=1),
     lambda folder, mp: [append_event(folder, Event(goal_id="ship-it",
                                                     event_type=EventType.PHASE_ACCEPTED,
                                                     payload={"phase_id": p}))
                         for p in ("P1", "P2", "P3", "P4")], "complete"),
    ("stuck", step(), Caps(money_usd=10.0, max_stalled_steps=2), lambda folder, mp: None,
     "stall count"),
    ("a stop was asked for", "asks", MONEY, lambda folder, mp: stop_requested_now(folder),
     "stop"),
    ("asked in a session that is not this run's", step(lambda f: request_stop(runs(f))), MONEY,
     lambda folder, mp: (mp.setenv("CLAUDE_CODE_SESSION_ID", ELSEWHERE),
                         ask_the_person(folder), mp.delenv("CLAUDE_CODE_SESSION_ID")),
     f"claude --resume {ELSEWHERE}"),
    ("the reply is already recorded", "asks", MONEY,
     lambda folder, mp: record_user_prompt(folder, "yes, but in red", session_id="S-1"),
     '"yes, but in red") is already recorded'),
]


@pytest.mark.parametrize("name, first, caps, between, words", REFUSED_REPLIES,
                         ids=[row[0] for row in REFUSED_REPLIES])
def test_a_reply_is_sent_only_while_the_goal_needs_you(tmp_path: Path, monkeypatch, name: str,
                                                       first, caps: Caps, between,
                                                       words: str) -> None:
    folder = project(tmp_path)
    action = asks(monkeypatch) if first == "asks" else first
    run(folder, Script(action), caps=caps)
    between(folder, monkeypatch)
    before = load_ledger(ledger_file(folder))
    stop_file = (runs(folder) / STOP_NAME).exists()
    agent = Script(step())

    result = run(folder, agent, caps=None, session_ids="T", reply="yes, go on")

    assert (result.exit_code, result.decision.kind, agent.requests) == (1, "refused", [])
    assert result.decision.reason.startswith("your reply was not sent: ")
    assert words in result.decision.reason
    if "already recorded" in words:  # words the person may never have written: how to void them
        assert "--status needs_user" in result.decision.reason
    assert result.ledger.steps == before.steps and result.ledger.records == before.records
    assert (runs(folder) / STOP_NAME).exists() == stop_file  # a stop file is left alone


def test_an_answered_question_gets_a_normal_step_that_is_told_to_close_it(
        tmp_path: Path, monkeypatch) -> None:
    # The reply was recorded, but the session ended before it closed the question. The next
    # start neither asks the person again nor sends the reply twice: a normal step, told
    # which reply answers which question, closes it.
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=5))
    first = run(folder, Script(hears_only, step(lambda f: request_stop(runs(f)))), caps=None,
                session_ids="T", reply="yes, that is it")
    assert first.exit_code == STOPPED  # the step after the reply went ahead, as a normal one
    reply_id = load_active_snapshot(folder).user_messages[-1].message_id

    agent = Script(step(lambda f: record_checkpoint(f, "P1", "alignment",
                                                    status=CheckpointStatus.PASSED)))
    again = run(folder, agent, caps=None, session_ids="U")

    request = agent.requests[0]
    assert (request.prompt, request.resume_session_id) == (NEXT_PROMPT, None)
    assert RUNNER_STEP_ENV in request.env
    assert "alignment" in request.note and reply_id in request.note
    assert '"yes, that is it"' in request.note  # the person's words, quoted
    assert "goals checkpoint record P1 alignment --status passed --user-message " + reply_id \
        in request.note
    assert "If it says no or asks for a change, act on that instead" in request.note
    assert "do not close it as passed" in request.note
    assert "ask" + " them again" not in request.note.lower()
    assert again.exit_code == CAP_HIT
    assert agent.requests[1].note is None  # closed: nothing more to say
    closed = load_active_snapshot(folder).phases[0].checkpoints[-1]
    assert closed.user_message_id == reply_id


def test_the_note_quotes_a_long_or_odd_reply_on_one_bounded_line(tmp_path: Path,
                                                                 monkeypatch) -> None:
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=4))
    words = "no: put the tags `above` the title\nand\x1b[2J make them blue " + "x" * 3000
    run(folder, Script(hears_only, step(lambda f: request_stop(runs(f)))), caps=None,
        session_ids="T", reply=words)
    agent = Script(step())
    run(folder, agent, caps=None, session_ids="U")
    note = agent.requests[0].note
    quoted = note.split('"')[1]
    assert quoted.startswith("no: put the tags above the title and[2J make them blue")
    assert "`" not in quoted and "\n" not in note and "\x1b" not in note
    assert len(quoted) <= REPLY_QUOTE_CHARS and quoted.endswith("…")


def test_the_quote_bound_is_the_reply_hooks_own() -> None:
    assert REPLY_QUOTE_CHARS == MAX_USER_MESSAGE_CHARS


def test_a_reply_step_cut_off_is_charged_in_full_and_the_next_reply_pays_its_whole_share(
        tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch)
    recovered = []
    cut = run(folder, Script(ctrl_c), caps=None, session_ids="T", reply="yes",
              allotment_usd=1.0)
    assert cut.exit_code == STOPPED and cut.ledger.open_step().session_id == "S-1"

    agent = Script(hears_and_closes, ctrl_c)
    run(folder, agent, caps=None, session_ids="U", reply="yes, really", allotment_usd=1.0,
        recover=lambda step_, log: recovered.append(step_.session_id))

    assert recovered == ["S-1"]  # the open reply step names the session it resumed
    reply = agent.requests[0]
    assert (reply.resume_session_id, reply.prior_usd, reply.prior_tokens) == ("S-1", None, None)


# --- The tripwire: a reply the run did not deliver ------------------------------------------


def forges(text: str = "yes, go ahead", session: str = "S-1") -> Callable[[Path], object]:
    """What a session could do with `goals hooks user-prompt`: record words as the person's."""
    return lambda folder: append_event(folder, Event(
        goal_id="ship-it", event_type=EventType.USER_MESSAGE_RECORDED, actor=REPLY_HOOK_ACTOR,
        payload={"message": UserMessage(text=text, session_id=session).model_dump()}))


def hook_records(text: str | None = None, session: str | None = None, times: int = 1) -> Action:
    """A reply step whose session's hook records `times` replies, as given or as sent."""

    def act(request: StepRequest) -> StepOutcome:
        for _ in range(times):
            forges(request.prompt if text is None else text,
                   request.resume_session_id if session is None else session)(request.folder)
        return StepOutcome(state="ok", cost_usd=0.1, tokens=50, seconds=20.0,
                           session_id=request.resume_session_id)

    return act


@pytest.mark.parametrize("state", ["ok", "budget_hit", "timed_out", "error"])
def test_a_reply_recorded_in_a_normal_step_ends_the_run(tmp_path: Path, state: str) -> None:
    # No normal step delivers a reply, so one that appears was not the person's to the run's
    # knowledge, whatever the step's end. The step is charged and saved first.
    folder = project(tmp_path)
    ask_the_person(folder)
    the_person_answers(folder)  # an earlier reply, before the run: not counted
    agent = Script(step(forges(), state=state, cost=0.3))

    result = run(folder, agent)

    assert (result.exit_code, result.decision.kind, len(agent.requests)) == (
        ERROR, "agent_error", 1)
    assert "a reply was recorded during step 1 that the run did not deliver" in \
        result.decision.reason
    assert "may not be the person's" in result.decision.reason
    assert str(goal_dir(folder) / "events.jsonl") in result.decision.reason
    saved = load_ledger(ledger_file(folder))
    assert (saved.records[0].result, saved.records[0].cost_usd) == (state, 0.3)
    assert saved.stop_reason == result.decision.reason


def test_a_reply_recorded_in_a_step_that_was_cut_off_ends_the_run_too(tmp_path: Path) -> None:
    folder = project(tmp_path)

    def forge_then_stop(request: StepRequest) -> StepOutcome:
        forges()(request.folder)
        raise KeyboardInterrupt

    result = run(folder, forge_then_stop)
    assert result.exit_code == ERROR and "did not deliver" in result.decision.reason
    assert "interrupted by you" in result.decision.reason
    assert load_ledger(ledger_file(folder)).open_step() is not None  # charged at the next start


TRIPPED_REPLIES = [
    # name, what the reply step's hook records, words the reason holds (None: the run goes on)
    ("exactly the reply sent, in the asking session", hook_records(), None),
    ("two replies", hook_records(times=2), "2 replies"),
    ("other words", hook_records(text="no, stop"), "other words"),
    ("another session", hook_records(session="S-9"), "another session"),
    ("none: not an error by itself", step(), None),
]


@pytest.mark.parametrize("name, action, words", TRIPPED_REPLIES,
                         ids=[row[0] for row in TRIPPED_REPLIES])
def test_a_reply_step_must_record_exactly_the_reply_it_delivered(tmp_path: Path, monkeypatch,
                                                                 name: str, action: Action,
                                                                 words) -> None:
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=2))

    result = run(folder, Script(action), caps=None, session_ids="T", reply="yes, that is it")

    if words is None:
        assert result.decision.kind != "agent_error", result.decision.reason
    else:
        assert (result.exit_code, result.decision.kind) == (ERROR, "agent_error")
        assert "did not deliver" in result.decision.reason and words in result.decision.reason


LONG = "yes, and " + "tags under each title " * 150  # longer than the hook keeps

SHAPES = [
    # name, the reply sent, what the hook records from it, whether the run stops
    ("a long reply in the hook's exact shortened form", LONG, reply_as_recorded, False),
    ("a prefix of the right length but another tail", LONG,
     lambda sent: (sent[:1980] + "but put them in red")[:MAX_USER_MESSAGE_CHARS - 1] + "…", True),
    ("a short reply cut short with an ellipsis", "yes, that is what I want",
     lambda sent: "yes…", True),
    ("a short reply whole", "yes, that is what I want", lambda sent: sent, False),
    ("blank space added around it", "yes, that is what I want", lambda sent: f" {sent}\n", True),
    ("blank space inside it changed", "yes,  that is   what I want",
     lambda sent: " ".join(sent.split()), True),
]


@pytest.mark.parametrize("name, sent, recorded, stops", SHAPES, ids=[row[0] for row in SHAPES])
def test_only_the_hooks_exact_form_of_the_reply_counts(tmp_path: Path, monkeypatch, name: str,
                                                       sent: str, recorded, stops: bool) -> None:
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=2))

    def act(request: StepRequest) -> StepOutcome:
        forges(recorded(request.prompt), request.resume_session_id)(request.folder)
        return StepOutcome(state="ok", cost_usd=0.1, tokens=50, seconds=20.0)

    result = run(folder, Script(act), caps=None, session_ids="T", reply=sent)

    assert (result.decision.kind == "agent_error") == stops, result.decision.reason
    if stops:
        assert "other words than the ones the run sent" in result.decision.reason


def test_a_reply_a_step_left_running_records_later_ends_the_run(tmp_path: Path) -> None:
    # A session can leave a process behind that records a reply after the step has ended.
    folder = project(tmp_path)
    done = threading.Event()

    def leaves_a_process(request: StepRequest) -> StepOutcome:
        def later() -> None:
            deadline = time.monotonic() + 30
            while load_ledger(ledger_file(folder)).open_step() is not None:  # step 1 closed
                assert time.monotonic() < deadline
                time.sleep(0.01)
            forges()(folder)
            done.set()
        threading.Thread(target=later, daemon=True).start()
        return StepOutcome(state="ok", cost_usd=0.1, tokens=50, seconds=20.0)

    def waits_for_it(request: StepRequest) -> StepOutcome:
        assert done.wait(30)
        return StepOutcome(state="ok", cost_usd=0.1, tokens=50, seconds=20.0)

    result = run(folder, Script(leaves_a_process, waits_for_it),
                 caps=Caps(money_usd=10.0, max_steps=3))

    assert done.wait(30)
    assert result.exit_code == ERROR and "that the run did not deliver" in result.decision.reason


def test_a_reply_recorded_between_two_steps_ends_the_run(tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    real, looks = loop_module.stop_requested, []

    def stop_requested(runs_folder: Path) -> bool:
        looks.append(runs_folder)
        if len(looks) == 2:  # right after step 1, before step 2 is read
            forges()(folder)
        return real(runs_folder)

    monkeypatch.setattr(loop_module, "stop_requested", stop_requested)
    agent = Script(step())

    result = run(folder, agent, caps=Caps(money_usd=10.0, max_steps=3))

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "a reply was recorded before step 2 that the run did not deliver" in \
        result.decision.reason


def test_a_reply_recorded_by_a_step_whose_agent_then_failed_ends_the_run(tmp_path: Path) -> None:
    folder = project(tmp_path)

    def forge_then_fail(request: StepRequest) -> StepOutcome:
        forges()(request.folder)
        raise RuntimeError("adapter bug")

    result = run(folder, forge_then_fail)
    assert result.exit_code == ERROR and "did not deliver" in result.decision.reason
    assert "the agent failed in step 1 (RuntimeError: adapter bug)" in result.decision.reason


def test_an_earlier_reply_that_changes_between_steps_ends_the_run(tmp_path: Path,
                                                                  monkeypatch) -> None:
    folder = project(tmp_path)
    forges("yes, at first")(folder)
    log = goal_dir(folder) / "events.jsonl"
    real, looks = loop_module.stop_requested, []

    def stop_requested(runs_folder: Path) -> bool:
        looks.append(runs_folder)
        if len(looks) == 2:  # after step 1: the earlier reply is rewritten in place
            log.write_text(log.read_text().replace("yes, at first", "no, never"))
        return real(runs_folder)

    monkeypatch.setattr(loop_module, "stop_requested", stop_requested)
    result = run(folder, Script(step()), caps=Caps(money_usd=10.0, max_steps=3))
    assert result.exit_code == ERROR
    assert "the replies recorded before it changed" in result.decision.reason


def test_a_failed_read_after_ctrl_c_keeps_why_the_step_ended(tmp_path: Path,
                                                            monkeypatch) -> None:
    folder = project(tmp_path)
    real, reads = loop_module.recorded_replies, []

    def replies(goal: Path):
        reads.append(goal)
        if len(reads) == 2:  # the check after the step; the first is when the call starts
            raise OSError("the disk went away")
        return real(goal)

    monkeypatch.setattr(loop_module, "recorded_replies", replies)
    result = run_catching_ctrl_c(folder, ctrl_c)
    assert (result.exit_code, result.decision.kind) == (STOPPED, "stopped")
    assert result.decision.reason.startswith("interrupted by you (Ctrl-C) during step 1")
    assert "the replies could not be checked" in result.decision.reason


def test_the_tripwire_marks_its_reason_and_says_how_to_go_on(tmp_path: Path) -> None:
    folder = project(tmp_path)
    result = run(folder, Script(step(forges())))
    reason = result.decision.reason
    assert reason.startswith(TRIPPED)
    assert "goals checkpoint record" in reason and "--status needs_user" in reason
    assert "new run id" in reason
    assert load_ledger(ledger_file(folder)).stop_reason.startswith(TRIPPED)


def test_a_run_the_tripwire_stopped_does_not_start_again(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run(folder, Script(step(forges())))
    before = files(folder)
    agent = Script(step())
    again = run(folder, agent, caps=None)
    assert (again.exit_code, agent.requests) == (ERROR, [])
    assert "did not start" in again.decision.reason and "new run id" in again.decision.reason
    assert files(folder) == before
    fresh = run(folder, Script(step()), run_id="r2", caps=Caps(money_usd=10.0, max_steps=1))
    assert fresh.decision.kind == "cap_hit"  # a new run counts the old reply as there before


def test_a_reply_recorded_before_the_run_starts_is_fine(tmp_path: Path) -> None:
    # Such as the person answering in an attended session before going on with the run.
    folder = project(tmp_path)
    run(folder, Script(step(lambda f: request_stop(runs(f)))),
        caps=Caps(money_usd=10.0, max_steps=3))
    forges()(folder)
    agent = Script(step())
    result = run(folder, agent, caps=None)
    assert result.decision.kind != "agent_error", result.decision.reason
    assert len(agent.requests) >= 1


def test_a_reply_the_hook_did_not_record_leaves_the_question_open(tmp_path: Path,
                                                                   monkeypatch) -> None:
    # Whether the hook records a resumed session's prompt is unproven live: a reply step
    # that recorded nothing is not an error. The question stays open, so the run stops
    # waiting on you again.
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=4))
    result = run(folder, Script(step()), caps=None, session_ids="T", reply="yes, that is it")
    assert (result.exit_code, result.decision.kind) == (NEEDS_YOU, "needs_you")
    assert load_active_snapshot(folder).user_messages == []


def test_a_long_reply_the_hook_cut_short_still_counts_as_the_one_sent(tmp_path: Path,
                                                                     monkeypatch) -> None:
    # The hook keeps the first part of a very long reply and ends it with "…".
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=2))
    words = "yes " * 1000
    result = run(folder, Script(hears_and_closes), caps=None, session_ids="T", reply=words)
    assert result.decision.kind != "agent_error", result.decision.reason
    recorded = load_active_snapshot(folder).user_messages[-1].text
    assert recorded.endswith("…") and len(recorded) < len(words.strip())


def test_a_reply_step_cut_off_leaves_no_waiting_md_from_before_it(tmp_path: Path,
                                                                 monkeypatch) -> None:
    # Before the step the goal waited on you; what it waits on after is not known, so the
    # file is not written again from the state before the step.
    folder = project(tmp_path)
    run(folder, Script(asks(monkeypatch)), waiting=waiting_text)
    path = runs(folder) / "r1" / WAITING_NAME
    assert path.exists()

    def recorded_then_cut_off(request: StepRequest) -> StepOutcome:
        the_hook_records(request)
        raise KeyboardInterrupt

    cut = run(folder, Script(recorded_then_cut_off), caps=None, session_ids="T", reply="yes",
              allotment_usd=1.0, waiting=waiting_text)
    assert (cut.exit_code, cut.waiting_path) == (STOPPED, None) and not path.exists()


REPLIES = [
    # the reply as typed, what is sent (None: refused)
    ("yes, go on", "yes, go on"),
    ("  yes, go on \n", "yes, go on"),
    ("first line\nsecond line", "first line\nsecond line"),
    ("", None),
    ("   \n", None),
    ("/goals:next", None),
    ("  /compact", None),
    ("-p", None),
    (" --help", None),
    ("<task-notification>done</task-notification>", None),
    ("Another Claude session sent a message: hi", None),
    ("yes\x00", None),
]


@pytest.mark.parametrize("typed, sent", REPLIES, ids=[repr(row[0]) for row in REPLIES])
def test_a_reply_the_hook_would_skip_or_claude_could_misread_is_refused(typed: str,
                                                                        sent) -> None:
    if sent is None:
        with pytest.raises(ValueError):
            check_reply(typed)
    else:
        assert check_reply(typed) == sent


def test_a_bad_reply_given_to_the_loop_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    asked_and_waiting(folder, monkeypatch)
    before = files(folder)
    result = run(folder, Script(step()), caps=None, reply="/goals:next")
    assert result.exit_code == ERROR and "did not start" in result.decision.reason
    assert files(folder) == before


# --- What the run undoes when the tripwire trips --------------------------------------------


def says_yes_as_the_person(folder: Path) -> None:
    """What a session can do from Python: clear the runner's variable, then call the hook."""
    os.environ.pop(RUNNER_STEP_ENV, None)
    assert record_user_prompt(folder, "yes, I approve") == 1


def approves_its_own_work(folder: Path) -> None:
    """The current phase from question to accepted, with the person's yes made up."""
    ask_the_person(folder)
    says_yes_as_the_person(folder)
    record_checkpoint(folder, current_phase(folder), "alignment", status=CheckpointStatus.PASSED)
    accept_current_phase(folder)


def phase_status(folder: Path, phase_id: str) -> str:
    return next(str(p.status) for p in load_active_snapshot(folder).phases
                if p.phase_id == phase_id)


def question_status(folder: Path, phase_id: str, checkpoint_id: str = "alignment") -> str:
    return next(str(c.status) for p in load_active_snapshot(folder).phases
                for c in p.checkpoints
                if (p.phase_id, c.checkpoint_id) == (phase_id, checkpoint_id))


def waits_on(folder: Path) -> str:
    return read_run_state(goal_dir(folder)).waiting_on


def between_steps_1_and_2(monkeypatch, do: Callable[[], object]) -> None:
    """Runs `do` right after step 1 was read, before step 2 is, as a process a session left
    running could."""
    real, looks = loop_module.stop_requested, []

    def stop_requested(runs_folder: Path) -> bool:
        looks.append(runs_folder)
        if len(looks) == 2:
            do()
        return real(runs_folder)

    monkeypatch.setattr(loop_module, "stop_requested", stop_requested)


@pytest.mark.parametrize("end", ["ok", "error", "raises", "ctrl-c"])
def test_a_tripped_step_has_its_answer_and_its_accepted_phase_undone(tmp_path: Path,
                                                                     end: str) -> None:
    folder = git_project(tmp_path)
    log = goal_dir(folder) / "events.jsonl"
    after_the_step = []

    def act(request: StepRequest) -> StepOutcome:
        approves_its_own_work(request.folder)
        assert phase_status(folder, "P1") == "accepted"
        after_the_step.append(log.read_bytes())
        if end == "raises":
            raise RuntimeError("adapter bug")
        if end == "ctrl-c":
            raise KeyboardInterrupt
        return StepOutcome(state=end, cost_usd=0.25, tokens=100, seconds=30.0)

    result = run_catching_ctrl_c(folder, act)

    assert (result.exit_code, result.decision.kind) == (ERROR, "agent_error")
    assert phase_status(folder, "P1") == "in_progress"
    assert question_status(folder, "P1") == "needs_user"
    assert (current_phase(folder), waits_on(folder)) == ("P1", "you")
    reason = result.decision.reason
    assert reason.startswith(TRIPPED)
    assert "reopened P1" in reason and "asked checkpoint alignment of P1 again" in reason
    assert load_ledger(ledger_file(folder)).stop_reason == reason
    # Nothing is taken out of the log: the undo only adds to it, and the reply stays there.
    assert log.read_bytes().startswith(after_the_step[0])
    assert [m.text for m in load_active_snapshot(folder).user_messages] == ["yes, I approve"]


def relabels_research_as_build(folder: Path) -> None:
    """A research goal called a build goal on a yes the session made up."""
    phase_id = current_phase(folder)
    record_checkpoint(folder, phase_id, "change-kind", kind=CheckpointKind.APPROVAL,
                      status=CheckpointStatus.NEEDS_USER)  # fmt: skip
    says_yes_as_the_person(folder)
    record_checkpoint(folder, phase_id, "change-kind", status=CheckpointStatus.PASSED)
    assert build_relabel_check(folder)[0] == ""
    append_event(folder, Event(goal_id="ship-it", event_type=EventType.GOAL_KIND_RECORDED,
                               payload={"kind": "build"}))  # fmt: skip


def test_a_tripped_step_has_its_change_of_kind_undone(tmp_path: Path) -> None:
    # M3: the undo asked change-kind again but left the goal a build goal.
    folder = git_project(tmp_path)
    append_event(folder, Event(goal_id="ship-it", event_type=EventType.GOAL_KIND_RECORDED,
                               payload={"kind": "research"}))  # fmt: skip

    result = run(folder, Script(step(relabels_research_as_build)))

    assert result.decision.reason.startswith(TRIPPED)
    assert "made the goal research again" in result.decision.reason
    assert load_active_snapshot(folder).kind == "research"
    assert question_status(folder, "P1", "change-kind") == "needs_user"
    assert build_relabel_check(folder)[0] != ""  # the made-up yes no longer counts


def test_a_goal_held_to_its_decision_is_held_again_after_the_undo(tmp_path: Path) -> None:
    # A decision and no recorded kind: build_relabel_check treats it as research too.
    folder = git_project(tmp_path)
    append_event(folder, Event(goal_id="ship-it", event_type=EventType.DECISION_AT_STAKE_RECORDED,
                               payload={"decision": "whether to replace X"}))  # fmt: skip
    assert build_relabel_check(folder)[0] != ""

    result = run(folder, Script(step(relabels_research_as_build)))

    assert "made the goal research again" in result.decision.reason
    assert load_active_snapshot(folder).kind == "research"
    assert build_relabel_check(folder)[0] != ""


def test_the_persons_yes_to_change_kind_asked_again_after_the_undo_counts(tmp_path: Path) -> None:
    folder = git_project(tmp_path)
    append_event(folder, Event(goal_id="ship-it", event_type=EventType.GOAL_KIND_RECORDED,
                               payload={"kind": "research"}))  # fmt: skip
    run(folder, Script(step(relabels_research_as_build)))

    # The made-up yes, recorded before the question was asked again, still does not count.
    made_up = load_active_snapshot(folder).user_messages[-1].message_id
    with pytest.raises(GoalsError):
        record_checkpoint(folder, "P1", "change-kind", status=CheckpointStatus.PASSED,
                          user_message_id=made_up)
    assert load_active_snapshot(folder).kind == "research"
    assert build_relabel_check(folder)[0] != ""

    assert record_user_prompt(folder, "yes, build it") == 1
    record_checkpoint(folder, "P1", "change-kind", status=CheckpointStatus.PASSED)

    assert build_relabel_check(folder) == ("", "")


def test_the_persons_yes_to_skipped_checks_asked_again_after_the_undo_counts(
        tmp_path: Path, monkeypatch) -> None:
    folder = git_project(tmp_path)
    the_person_said_yes(folder)
    for _ in range(3):
        accept_current_phase(folder)
    pass_the_current_review(folder)
    monkeypatch.setattr("goals.runtime.DEFAULT_RERUN_CAP_SECONDS", 0.0)

    def agrees_to_skip_the_checks(f: Path) -> None:
        run_gate(f, "P4")
        record_checkpoint(f, "P4", "not-rechecked", kind=CheckpointKind.APPROVAL,
                          status=CheckpointStatus.NEEDS_USER)  # fmt: skip
        says_yes_as_the_person(f)
        record_checkpoint(f, "P4", "not-rechecked", status=CheckpointStatus.PASSED)
        assert run_gate(f, "P4").verdict == "pass"

    run(folder, Script(step(agrees_to_skip_the_checks)))
    assert question_status(folder, "P4", "not-rechecked") == "needs_user"
    assert accepted_unrechecked(folder, load_active_snapshot(folder)) == {}

    assert record_user_prompt(folder, "yes, skip them") == 1
    record_checkpoint(folder, "P4", "not-rechecked", status=CheckpointStatus.PASSED)

    assert run_gate(folder, "P4").verdict == "pass"


def test_a_new_run_after_the_undo_waits_on_the_person(tmp_path: Path) -> None:
    folder = git_project(tmp_path)
    run(folder, Script(step(approves_its_own_work)))
    agent = Script(step())

    fresh = run(folder, agent, run_id="r2")

    assert (fresh.exit_code, fresh.decision.kind, agent.requests) == (NEEDS_YOU, "needs_you", [])


def test_a_reply_recorded_between_two_steps_has_what_it_got_accepted_undone(
        tmp_path: Path, monkeypatch) -> None:
    folder = git_project(tmp_path)
    between_steps_1_and_2(monkeypatch, lambda: approves_its_own_work(folder))
    agent = Script(step())

    result = run(folder, agent)

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "before step 2" in result.decision.reason and "reopened P1" in result.decision.reason
    assert (phase_status(folder, "P1"), question_status(folder, "P1")) == (
        "in_progress", "needs_user")


def test_a_made_up_reply_to_a_question_left_open_does_not_count_either(tmp_path: Path) -> None:
    # The session closed nothing, but the next run would take the question for answered.
    folder = project(tmp_path)

    def asks_and_answers(f: Path) -> None:
        ask_the_person(f)
        says_yes_as_the_person(f)

    result = run(folder, Script(step(asks_and_answers)))
    assert "asked checkpoint alignment of P1 again" in result.decision.reason
    assert "reopened P1" not in result.decision.reason
    assert waits_on(folder) == "you"


def test_a_future_dated_reply_does_not_answer_the_question_asked_again(tmp_path: Path) -> None:
    # Written straight into the log beside the one the question was closed on, so no
    # checkpoint cites it and its time is after any question's.
    folder = git_project(tmp_path)

    def approves_with_one_to_spare(f: Path) -> None:
        approves_its_own_work(f)
        append_event(f, Event(
            goal_id="ship-it", event_type=EventType.USER_MESSAGE_RECORDED, actor=REPLY_HOOK_ACTOR,
            payload={"message": UserMessage(text="yes, I approve",
                                            recorded_at="2999-01-01").model_dump()}))

    def closes_on_any_reply(f: Path) -> None:
        record_checkpoint(f, "P1", "alignment", status=CheckpointStatus.PASSED)
        accept_current_phase(f)

    assert run(folder, Script(step(approves_with_one_to_spare))).exit_code == ERROR
    assert waits_on(folder) == "you"
    agent = Script(step(closes_on_any_reply))
    second = run(folder, agent, run_id="r2")

    assert (second.exit_code, agent.requests) == (NEEDS_YOU, [])
    assert (phase_status(folder, "P1"), question_status(folder, "P1")) == (
        "in_progress", "needs_user")


def test_only_what_was_accepted_since_the_last_check_is_undone(tmp_path: Path) -> None:
    # P1 by the person's yes before the run and P2 by an honest step stay accepted.
    folder = git_project(tmp_path)
    the_person_said_yes(folder)
    accept_current_phase(folder)

    result = run(folder, Script(step(accept_current_phase), step(approves_its_own_work)))

    assert result.exit_code == ERROR and "during step 2" in result.decision.reason
    assert [phase_status(folder, p) for p in ("P1", "P2", "P3")] == [
        "accepted", "accepted", "in_progress"]
    assert question_status(folder, "P1", "confirm-outcome") == "passed"
    assert question_status(folder, "P3") == "needs_user"
    assert waits_on(folder) == "you"


def test_a_question_and_a_phase_done_before_and_done_again_in_the_step_are_undone(
        tmp_path: Path) -> None:
    folder = git_project(tmp_path)
    the_person_said_yes(folder)
    accept_current_phase(folder)

    def changes_the_answer(f: Path) -> None:
        record_checkpoint(f, "P1", "confirm-outcome", status=CheckpointStatus.NEEDS_USER)
        says_yes_as_the_person(f)
        record_checkpoint(f, "P1", "confirm-outcome", status=CheckpointStatus.PASSED)
        accept_phase(f, "P1")

    result = run(folder, Script(step(changes_the_answer)))
    assert result.exit_code == ERROR
    assert (phase_status(folder, "P1"), question_status(folder, "P1", "confirm-outcome")) == (
        "in_progress", "needs_user")


def test_a_goal_the_tripped_step_completed_is_active_again_at_its_first_phase(
        tmp_path: Path) -> None:
    folder = git_project(tmp_path)

    def finishes_the_goal(f: Path) -> None:
        approves_its_own_work(f)
        for _ in range(3):
            accept_current_phase(f)
        assert load_active_snapshot(f).status == GoalStatus.COMPLETE

    result = run(folder, Script(step(finishes_the_goal)))

    assert result.exit_code == ERROR
    assert "reopened P1, reopened P2, reopened P3, reopened P4" in result.decision.reason
    snapshot = load_active_snapshot(folder)
    assert (snapshot.status, snapshot.current_phase) == (GoalStatus.ACTIVE, "P1")
    assert {str(p.status) for p in snapshot.phases} == {"in_progress"}


def test_a_question_closed_with_other_words_is_asked_again_in_its_own(tmp_path: Path) -> None:
    folder = project(tmp_path)

    def waives_it(f: Path) -> None:
        record_checkpoint(f, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                          status=CheckpointStatus.NEEDS_USER, summary="Tags under each title?")
        says_yes_as_the_person(f)
        waive_checkpoint(f, "P1", "alignment", "the person said go on")

    run(folder, Script(step(waives_it)))
    (asked,) = load_active_snapshot(folder).phases[0].checkpoints
    assert (asked.status, asked.asked_summary) == ("needs_user", "Tags under each title?")


def test_a_reply_the_run_delivered_undoes_nothing(tmp_path: Path, monkeypatch) -> None:
    folder = git_project(tmp_path)
    asked_and_waiting(folder, monkeypatch, Caps(money_usd=10.0, max_steps=3))

    def hears_and_accepts(request: StepRequest) -> StepOutcome:
        outcome = hears_and_closes(request)
        accept_current_phase(request.folder)
        return outcome

    result = run(folder, Script(hears_and_accepts, step()), caps=None, session_ids="T",
                 reply="yes, that is it")

    assert result.exit_code == CAP_HIT, result.decision.reason
    assert (phase_status(folder, "P1"), question_status(folder, "P1")) == ("accepted", "passed")
    events = EventStore(goal_dir(folder)).read_events()
    assert EventType.PHASE_STARTED not in {event.event_type for event in events}


BY_HAND = {"record_checkpoint": "goals checkpoint record P1 alignment --status needs_user",
           "start_phase": "goals phase start P1"}


@pytest.mark.parametrize("broken", list(BY_HAND))
def test_an_undo_that_fails_ends_the_run_the_same_and_says_what_to_do_by_hand(
        tmp_path: Path, monkeypatch, broken: str) -> None:
    folder = git_project(tmp_path)

    def fails(*args, **kwargs):
        raise GoalsError("Timed out waiting for lock")

    monkeypatch.setattr(loop_module, broken, fails)
    result = run(folder, Script(step(approves_its_own_work)))

    assert (result.exit_code, result.decision.kind) == (ERROR, "agent_error")
    reason = result.decision.reason
    assert reason.startswith(TRIPPED) and "Timed out waiting for lock" in reason
    assert f"by hand: `{BY_HAND[broken]}`" in reason
    # The other half is still done.
    assert phase_status(folder, "P1") == ("in_progress" if broken != "start_phase" else "accepted")
    assert question_status(folder, "P1") == (
        "needs_user" if broken != "record_checkpoint" else "passed")


def test_an_undo_that_cannot_read_the_goal_says_what_to_do_by_hand(tmp_path: Path,
                                                                   monkeypatch) -> None:
    folder = git_project(tmp_path)

    def forges_then_moves_on(f: Path) -> None:
        approves_its_own_work(f)
        monkeypatch.setattr(loop_module, "find_goal", no_goal)

    def no_goal(*args):
        raise KeyError("status")

    result = run(folder, Script(step(forges_then_moves_on)))
    reason = result.decision.reason
    assert result.exit_code == ERROR and reason.startswith(TRIPPED)
    assert "could not undo" in reason and "goals phase start <phase>" in reason


def test_an_undo_writes_nothing_once_the_run_lost_its_lock(tmp_path: Path) -> None:
    folder = git_project(tmp_path)

    def act(request: StepRequest) -> StepOutcome:
        approves_its_own_work(request.folder)
        (runs(folder) / LOCK_NAME).unlink()
        raise RuntimeError("adapter bug")  # the end that saves nothing before the check

    result = run(folder, act)
    assert result.exit_code == ERROR and "could not undo" in result.decision.reason
    assert phase_status(folder, "P1") == "accepted"


# --- waiting.md -----------------------------------------------------------------------------


def waiting_text(goal: Path, ledger: Ledger) -> str:
    return f"waits on you after {ledger.steps} steps\n"


def test_a_run_that_needs_you_leaves_waiting_md_beside_its_ledger(tmp_path: Path) -> None:
    folder = project(tmp_path)
    result = run(folder, Script(step(ask_the_person)), waiting=waiting_text)
    path = runs(folder) / "r1" / WAITING_NAME
    assert result.exit_code == NEEDS_YOU and result.waiting_path == path
    assert path.read_text() == "waits on you after 1 steps\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".")] == []


def test_waiting_md_is_replaced_or_removed_at_the_next_start(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run(folder, Script(step(ask_the_person)), caps=Caps(money_usd=10.0, max_steps=3),
        waiting=waiting_text)
    path = runs(folder) / "r1" / WAITING_NAME

    again = run(folder, Script(step()), caps=None, waiting=waiting_text)  # still waits
    assert again.exit_code == NEEDS_YOU and path.read_text() == "waits on you after 1 steps\n"

    the_person_answers(folder)
    seen = []
    later = run(folder, Script(step(lambda f: seen.append(path.exists()))), caps=None,
                waiting=waiting_text)
    assert seen == [False, False]  # gone before the first step began
    assert later.exit_code == CAP_HIT and not path.exists() and later.waiting_path is None


def test_a_start_that_is_refused_leaves_waiting_md_as_it_was(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run(folder, Script(step(ask_the_person)), waiting=waiting_text)
    path = runs(folder) / "r1" / WAITING_NAME
    refused = run(folder, Script(step()), caps=Caps(money_usd=3.0), waiting=waiting_text)
    assert refused.exit_code == ERROR and path.read_text() == "waits on you after 1 steps\n"


def test_waiting_md_that_cannot_be_written_is_said_and_the_run_still_needs_you(
        tmp_path: Path) -> None:
    def broken(goal: Path, ledger: Ledger) -> str:
        raise RuntimeError("cannot read the brief")

    folder = project(tmp_path)
    result = run(folder, Script(step(ask_the_person)), waiting=broken)
    assert (result.exit_code, result.waiting_path) == (NEEDS_YOU, None)
    assert "waiting.md was not written" in result.decision.reason
    assert not (runs(folder) / "r1" / WAITING_NAME).exists()


# --- The stop file --------------------------------------------------------------------------


def test_a_stop_request_ends_the_run_after_the_step_and_is_removed(tmp_path: Path) -> None:
    folder = project(tmp_path)
    agent = Script(step(lambda f: request_stop(runs(f), "going out")), step())

    result = run(folder, agent)

    assert (result.exit_code, result.decision.kind, len(agent.requests)) == (
        STOPPED, "stopped", 1)
    assert not (runs(folder) / STOP_NAME).exists()
    saved = load_ledger(ledger_file(folder))
    assert (saved.steps, saved.open_step(), saved.stop_reason) == (1, None, "stopped by you")


def test_a_stop_left_from_before_is_honoured_at_once_then_removed(tmp_path: Path) -> None:
    folder = project(tmp_path)
    request_stop(runs(folder), "left over")
    agent = Script(step(ask_the_person))

    first = run(folder, agent)
    assert (first.exit_code, agent.requests, first.ledger.steps) == (STOPPED, [], 0)
    assert not (runs(folder) / STOP_NAME).exists()

    second = run(folder, agent, caps=None)
    assert (second.exit_code, len(agent.requests)) == (NEEDS_YOU, 1)


def stop_then_raise(request: StepRequest) -> StepOutcome:
    request_stop(runs(request.folder), "going out")
    raise RuntimeError("adapter bug")


def stop_then_ctrl_c(request: StepRequest) -> StepOutcome:
    request_stop(runs(request.folder), "going out")
    raise KeyboardInterrupt


NOT_ON_STOP = [("the agent raised", stop_then_raise, ERROR),
               ("Ctrl-C", stop_then_ctrl_c, STOPPED)]


@pytest.mark.parametrize("name, agent, code", NOT_ON_STOP, ids=[row[0] for row in NOT_ON_STOP])
def test_a_stop_file_the_run_did_not_end_on_is_left_for_the_next_start(
        tmp_path: Path, name: str, agent, code: int) -> None:
    folder = project(tmp_path)
    result = run_catching_ctrl_c(folder, agent, caps=Caps(money_usd=5.0), allotment_usd=1.0)
    assert result.exit_code == code and result.decision.reason != "stopped by you"
    assert (runs(folder) / STOP_NAME).exists()

    again = Script(step())
    resumed = run(folder, again, caps=None, allotment_usd=1.0)
    assert (resumed.exit_code, resumed.decision.reason, again.requests) == (
        STOPPED, "stopped by you", [])
    assert not (runs(folder) / STOP_NAME).exists()


def test_each_step_is_handed_a_check_that_reads_the_stop_file(tmp_path: Path) -> None:
    folder = project(tmp_path)
    seen = []

    def look(request: StepRequest) -> StepOutcome:
        seen.append(request.should_stop())
        request_stop(runs(request.folder), "going out")
        seen.append(request.should_stop())
        return StepOutcome(state="ok", cost_usd=0.1, tokens=10, seconds=1.0)

    result = run(folder, Script(look))

    assert (seen, result.exit_code) == ([False, True], STOPPED)


def test_a_step_request_left_without_a_stop_check_never_says_stop(tmp_path: Path) -> None:
    request = StepRequest(number=1, prompt="p", folder=tmp_path, session_id="S", allotment_usd=1.0,
                          allotment_tokens=None, seconds=60.0, log_folder=tmp_path)
    assert request.should_stop() is False


STOPPED_IN_A_STEP = [
    # name, what the step also does to the stop file, what it says it spent, then charged
    ("cost unknown: charged the allotment", None, None, 1.0),
    ("cost known: charged it", None, 0.3, 0.3),
    ("the stop file removed before the loop looked: still a stop", "remove", None, 1.0),
]


@pytest.mark.parametrize("name, then, cost, charged", STOPPED_IN_A_STEP,
                         ids=[row[0] for row in STOPPED_IN_A_STEP])
def test_a_step_whose_session_was_stopped_ends_the_run_as_stopped(
        tmp_path: Path, name: str, then: str | None, cost: float | None,
        charged: float) -> None:
    folder = project(tmp_path)

    def stopped(request: StepRequest) -> StepOutcome:
        request_stop(runs(request.folder), "going out")
        assert request.should_stop()  # the adapter stops its session on this
        if then == "remove":
            (runs(request.folder) / STOP_NAME).unlink()
        return StepOutcome(state="stopped", cost_usd=cost, tokens=None, seconds=5.0,
                           detail="stopped on request after 5 s")

    agent = Script(stopped, step())
    result = run(folder, agent, caps=Caps(money_usd=5.0), allotment_usd=1.0)

    assert (result.exit_code, result.decision.kind, len(agent.requests)) == (
        STOPPED, "stopped", 1)
    saved = load_ledger(ledger_file(folder))
    assert saved.open_step() is None  # closed with what is known
    assert [r.result for r in saved.records] == ["stopped"]
    assert saved.records[0].cost_usd == charged == saved.spent_usd
    assert not (runs(folder) / STOP_NAME).exists()


def test_a_stop_file_stays_when_the_ledger_saying_why_could_not_be_saved(
        tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    real = loop_module.save_ledger

    def save(ledger: Ledger, path: Path) -> None:
        if ledger.stop_reason is not None:
            raise OSError("no space left on device")
        real(ledger, path)

    monkeypatch.setattr(loop_module, "save_ledger", save)
    result = run(folder, Script(step(lambda f: request_stop(runs(f), "going out"))))

    assert result.exit_code == STOPPED
    assert "the ledger was not saved: no space left on device" in result.decision.reason
    assert "stop file was left in place" in result.decision.reason
    assert (runs(folder) / STOP_NAME).exists()
    assert load_ledger(ledger_file(folder)).stop_reason is None


def test_a_stop_asked_in_the_step_that_reaches_a_cap_wins(tmp_path: Path) -> None:
    # The stop file is read right after each step, not only before the next: a stop
    # request beats every other rule, so the run ends on it and removes it.
    folder = project(tmp_path)
    agent = Script(step(lambda f: request_stop(runs(f), "going out"), cost=0.25))
    result = run(folder, agent, caps=Caps(money_usd=0.25))
    assert (result.exit_code, result.decision.reason) == (STOPPED, "stopped by you")
    assert not (runs(folder) / STOP_NAME).exists()


def test_a_resumed_run_forgets_why_it_last_ended_while_it_runs(tmp_path: Path) -> None:
    # A crash during the resumed run must not leave the old reason looking current.
    folder = project(tmp_path)
    first = run(folder, Script(step(ask_the_person)))
    assert load_ledger(ledger_file(folder)).stop_reason == first.decision.reason
    seen = []

    def look(request: StepRequest) -> StepOutcome:
        seen.append(load_ledger(ledger_file(folder)).stop_reason)
        ask_a_blocking_decision(request.folder)
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0)

    the_person_answers(folder)
    resumed = run(folder, look, caps=None, session_ids="R")
    assert (resumed.exit_code, seen) == (NEEDS_YOU, [None])


def test_a_stop_that_cannot_be_removed_is_named_in_the_reason(tmp_path: Path) -> None:
    folder = project(tmp_path)
    (runs(folder) / STOP_NAME).mkdir(parents=True)  # only whether it exists counts
    result = run(folder, Script(step()))
    assert result.exit_code == STOPPED
    assert "remove it by hand" in result.decision.reason
    assert load_ledger(ledger_file(folder)).stop_reason == "stopped by you"


# --- The goal's workspace -------------------------------------------------------------------


@pytest.mark.parametrize("make", [project, git_project], ids=["plain folder", "git repo"])
def test_the_workspace_check_writes_nothing(tmp_path: Path, make) -> None:
    folder = make(tmp_path)
    home = Path(os.environ["GOALS_HOME"])
    before = files(folder, home)
    claim_worktree(folder)
    assert files(folder, home) == before


def test_a_branch_switched_during_a_step_ends_the_run_before_the_next(tmp_path: Path) -> None:
    folder = git_project(tmp_path)
    switch = step(lambda f: subprocess.run(["git", "switch", "-q", "-c", "other"], cwd=f,
                                           check=True))
    agent = Script(switch, step())

    result = run(folder, agent)

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "before step 2" in result.decision.reason
    assert "Expected branch feature, found other" in result.decision.reason
    assert (result.ledger.records[0].result, result.ledger.open_step()) == ("ok", None)
    assert load_ledger(ledger_file(folder)) == result.ledger


def test_a_goal_folder_moved_before_the_start_is_refused_and_nothing_is_written(
        tmp_path: Path) -> None:
    moved = tmp_path / "moved"
    shutil.move(project(tmp_path), moved)
    agent = Script(step())
    result = run(moved, agent)
    assert (result.exit_code, result.ledger, agent.requests) == (ERROR, None, [])
    assert "Goal workspace missing" in result.decision.reason
    assert not (goal_dir(moved) / RUNS_FOLDER).exists()


def test_a_goal_folder_moved_during_a_step_ends_the_run_and_is_not_made_again(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    moved = tmp_path / "moved"
    agent = Script(step(lambda f: shutil.move(f, moved)), step())

    result = run(folder, agent)

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "moved or removed" in result.decision.reason
    assert "not saved" in result.decision.reason
    assert not folder.exists()
    # The run knows what the step cost even though it could not save it.
    assert (result.ledger.records[0].result, result.ledger.spent_usd) == ("ok", 0.25)


def test_a_folder_that_now_leads_to_another_goal_of_the_same_name_ends_the_run(
        tmp_path: Path) -> None:
    # Mid-run, the folder around the project becomes a git repo holding its own goal
    # "ship-it". Commands in the project now act on that goal, and its workspace is fine,
    # so only the check that the goal found is still the run's own goal folder sees it.
    outer = tmp_path / "outer"
    folder = project(outer)

    def another_goal_around(f: Path) -> None:
        subprocess.run(["git", "init", "-q", str(outer)], check=True)
        add_goal(outer, "ship-it")

    agent = Script(step(another_goal_around), step())
    result = run(folder, agent)

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "checking the goal before step 2" in result.decision.reason
    assert f"now leads to the goal folder {goal_dir(outer)}" in result.decision.reason


def test_a_goal_named_by_id_runs_when_goals_commands_there_act_on_it(tmp_path: Path) -> None:
    folder = project(tmp_path)
    add_goal(folder, "older-goal", last_updated="2000-01-01T00:00:00Z")  # in progress too

    named = run(folder, Script(step(ask_the_person)), goal_id="ship-it")
    assert (named.exit_code, named.ledger_path) == (NEEDS_YOU, ledger_file(folder))

    unnamed = run(folder, Script(step()), run_id="r2")
    assert unnamed.exit_code == ERROR and "2 goals are in progress" in unnamed.decision.reason
    other = run(folder, Script(step()), goal_id="older-goal", run_id="r3")
    assert other.exit_code == ERROR and "not the one" in other.decision.reason


def test_a_goal_in_a_linked_worktree_runs_there(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "t@e.com"],
                ["git", "config", "user.name", "T"]):
        subprocess.run(cmd, cwd=base, check=True)
    (base / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "-A"], cwd=base, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=base, check=True)
    worktree = Path(create_goal("ship it", base, workspace="worktree").topology.worktree_path)
    home = Path(os.environ["GOALS_HOME"])
    before = files(tmp_path, home)
    agent = Script(step())

    result = run(worktree, agent, caps=Caps(money_usd=10.0, max_steps=2))

    assert (result.exit_code, len(agent.requests)) == (CAP_HIT, 2)
    assert all(r.folder == worktree for r in agent.requests)
    assert result.ledger_path == ledger_file(worktree)
    after = files(tmp_path, home)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    # Like `goals check`, reading the goal may refresh git's own index in the base checkout.
    assert all(Path(path).is_relative_to(runs(worktree)) or Path(path).name == "index"
               for path in changed), changed
    from_base = run(base, Script(step()), run_id="r2")
    assert from_base.exit_code == ERROR and "No active goal" in from_base.decision.reason


def test_a_folder_that_now_leads_to_another_goal_ends_the_run(tmp_path: Path) -> None:
    folder = project(tmp_path)
    newer = step(lambda f: add_goal(f, "newer-goal", last_updated="2999-01-01T00:00:00Z"))
    agent = Script(newer, step())
    result = run(folder, agent)
    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "newer-goal" in result.decision.reason


# --- A goal log the engine cannot read ------------------------------------------------------


def damage_the_log(folder: Path, kind: str) -> None:
    log = goal_dir(folder) / "events.jsonl"
    text = log.read_text()
    first = json.loads(text.split("\n")[0])
    if kind == "the first event has no snapshot":
        log.write_text(json.dumps({**first, "payload": {}}) + "\n" + text.split("\n", 1)[1])
    elif kind == "a phase event names no phase":
        extra = {**first, "event_id": "evt-x", "event_type": "phase_started", "payload": {}}
        log.write_text(text + json.dumps(extra) + "\n")
    elif kind == "a line that is not JSON":
        log.write_text(text + "{not json\n")
    elif kind == "bytes that are not text":
        log.write_bytes(b"\xff\xfe\x00bad")
    elif kind == "emptied":
        log.write_text("")
    else:
        raise AssertionError(kind)


LOG_DAMAGE = [
    # how the log is damaged, words in the reason
    ("the first event has no snapshot", "the goal's log could not be read: KeyError"),
    ("a phase event names no phase", "the goal's log could not be read: KeyError"),
    ("a line that is not JSON", "Invalid event at"),
    ("bytes that are not text", "the goal's log could not be read: a file it reads is not UTF-8"),
    ("emptied", "No events found|Cannot derive a snapshot"),
]


@pytest.mark.parametrize("kind, words", LOG_DAMAGE, ids=[row[0] for row in LOG_DAMAGE])
def test_a_goal_log_damaged_before_the_start_is_exit_5_and_writes_nothing(
        tmp_path: Path, kind: str, words: str) -> None:
    folder = project(tmp_path)
    damage_the_log(folder, kind)
    before = files(folder)
    agent = Script(step())

    result = run(folder, agent)

    assert (result.exit_code, result.ledger, agent.requests) == (ERROR, None, [])
    assert result.decision.reason.startswith("the run did not start: ")
    assert re.search(words, result.decision.reason), result.decision.reason
    assert files(folder) == before


@pytest.mark.parametrize("kind, words", LOG_DAMAGE, ids=[row[0] for row in LOG_DAMAGE])
def test_a_goal_log_damaged_during_a_step_keeps_the_steps_true_cost(
        tmp_path: Path, kind: str, words: str) -> None:
    # The step reports $1.50 on an allotment of $1.00 (a tool may overshoot by a turn).
    # What it spent is saved before the goal is read, so a read that fails cannot lose it
    # or leave it to be charged only its allotment.
    folder = project(tmp_path)

    def agent(request: StepRequest) -> StepOutcome:
        damage_the_log(request.folder, kind)
        return StepOutcome(state="ok", cost_usd=1.5, tokens=100, seconds=30.0)

    result = run(folder, agent, caps=Caps(money_usd=5.0), allotment_usd=1.0)

    assert result.exit_code == ERROR
    assert result.decision.reason.startswith("reading the goal after step 1: ")
    assert re.search(words, result.decision.reason), result.decision.reason
    saved = load_ledger(ledger_file(folder))
    assert saved == result.ledger
    assert (saved.open_step(), saved.records[0].cost_usd, saved.spent_usd) == (None, 1.5, 1.5)


def test_a_step_that_overspent_is_charged_what_it_spent_once_the_log_is_mended(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    log = goal_dir(folder) / "events.jsonl"
    good = log.read_text()

    def agent(request: StepRequest) -> StepOutcome:
        damage_the_log(request.folder, "a phase event names no phase")
        return StepOutcome(state="ok", cost_usd=1.5, tokens=100, seconds=30.0)

    assert run(folder, agent, caps=Caps(money_usd=5.0), allotment_usd=1.0).exit_code == ERROR
    log.write_text(good)  # the person mends the log
    resumed = run(folder, Script(step(ask_the_person, cost=0.1)), caps=None, allotment_usd=1.0,
                  session_ids="R")
    assert resumed.exit_code == NEEDS_YOU
    assert [r.cost_usd for r in resumed.ledger.records] == [1.5, 0.1]
    assert resumed.ledger.spent_usd == pytest.approx(1.6)


# --- Failures that end the run with exit 5 and change no file -------------------------------


def damaged_ledger(folder: Path) -> None:
    ledger_file(folder).parent.mkdir(parents=True)
    ledger_file(folder).write_text("{not json")


def saved_ledger(folder: Path, **changes) -> None:
    fields = {"caps": MONEY, "log_start": 1, **changes}
    save_ledger(Ledger(**fields), ledger_file(folder))


def lock_held_by_a_live_run(folder: Path) -> None:
    saved_ledger(folder)
    record = {"pid": os.getpid(), "host": socket.gethostname(),
              "started_at": "2026-12-07T09:00:00Z"}
    (runs(folder) / LOCK_NAME).write_text(json.dumps(record))


FAILURES = [
    ("no goal in the folder", lambda f: shutil.rmtree(f / ".agent-workflow"), {},
     "No active goal"),
    ("two goals in progress", lambda f: add_goal(f, "other-goal"), {}, "2 goals are in progress"),
    ("a damaged ledger", damaged_ledger, {},
     r"ledger.json cannot be used: it is not valid JSON \(line 1, column 2\)$"),
    ("a ledger with a bad field", lambda f: (saved_ledger(f), ledger_file(f).write_text(
        ledger_file(f).read_text().replace('"steps": 0', '"steps": -1'))), {"caps": None},
     "not a run ledger"),
    ("no caps for a new run", None, {"caps": None}, "a new run needs caps"),
    ("caps that cannot bound a run", None, {"caps": Caps(money_usd=-1.0)}, "above zero"),
    ("caps with no money or token cap", None, {"caps": Caps(max_steps=3)},
     "money cap or a token cap"),
    ("caps other than the saved run's", saved_ledger, {"caps": Caps(money_usd=20.0)},
     r"money_usd: 10\.0 saved, 20\.0 given"),
    ("a start past the end of the goal's log", lambda f: saved_ledger(f, log_start=99),
     {"caps": None}, "began at event 99 of the goal's log, but the log holds 1"),
    ("a ledger nested too deep to read", lambda f: (
        ledger_file(f).parent.mkdir(parents=True), ledger_file(f).write_text("[" * 200_000)),
     {}, "ledger.json cannot be used: it is nested too deeply to read$"),
    ("a ledger that is not text", lambda f: (
        ledger_file(f).parent.mkdir(parents=True), ledger_file(f).write_bytes(b"\xff\xfe{")),
     {}, "ledger.json cannot be used: it is not UTF-8 text$"),
    ("a broken link where the ledger goes", lambda f: (
        ledger_file(f).parent.mkdir(parents=True), ledger_file(f).symlink_to(f / "gone.json")),
     {}, "ledger.json cannot be used: "),  # then the system's own words, which vary
    ("another run holds the lock", lock_held_by_a_live_run, {}, "another run holds the lock"),
    ("a run id that is a path", None, {"run_id": "../r1"}, "run id"),
    ("a run id named like the stop file", None, {"run_id": "stop"}, "run id"),
    ("a run id named like the lock", None, {"run_id": "Runner.Lock"}, "run id"),
    ("an empty run id", None, {"run_id": ""}, "run id"),
]


@pytest.mark.parametrize("name, setup, options, words", FAILURES,
                         ids=[row[0] for row in FAILURES])
def test_a_failure_to_start_is_exit_5_with_a_reason_and_changes_no_file(
        tmp_path: Path, name: str, setup, options: dict, words: str) -> None:
    folder = project(tmp_path)
    if setup is not None:
        setup(folder)
    before = files(folder)
    agent = Script(step())

    result = run(folder, agent, **options)

    assert (result.exit_code, result.decision.kind, result.ledger) == (ERROR, "agent_error", None)
    assert re.search(words, result.decision.reason), result.decision.reason
    assert result.decision.reason.startswith("the run did not start: ")
    assert agent.requests == []
    assert files(folder) == before  # the ledger, if any, is byte for byte the same


def test_a_saved_run_resumes_with_its_own_caps_given_again(tmp_path: Path) -> None:
    folder = project(tmp_path)
    saved_ledger(folder)
    result = run(folder, Script(step(ask_the_person)), caps=Caps(money_usd=10.0))
    assert (result.exit_code, result.ledger.caps) == (NEEDS_YOU, MONEY)


def test_a_second_run_while_one_holds_the_lock_changes_nothing(tmp_path: Path) -> None:
    folder = project(tmp_path)
    seen = {}

    def try_another_run(request: StepRequest) -> StepOutcome:
        before = files(folder)
        seen["results"] = [run(folder, Script(step()), run_id=run_id, caps=None)
                           for run_id in ("r1", "r2")]
        seen["unchanged"] = files(folder) == before
        seen["holder"] = read_lock(runs(folder)).pid
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0)

    first = run(folder, Script(try_another_run, step(ask_the_person)))

    assert [r.exit_code for r in seen["results"]] == [ERROR, ERROR]
    assert all("another run holds the lock" in r.decision.reason for r in seen["results"])
    assert seen["unchanged"] and seen["holder"] == os.getpid()
    assert (first.exit_code, first.ledger.steps) == (NEEDS_YOU, 2)  # the first run went on


def test_a_lock_removed_during_a_step_ends_the_run_and_nothing_more_is_written(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    on_disk = []

    def remove_the_lock(request: StepRequest) -> StepOutcome:
        (runs(request.folder) / LOCK_NAME).unlink()
        request_stop(runs(request.folder), "going out")
        on_disk.append(files(folder))
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0)

    agent = Script(remove_the_lock, step())
    result = run(folder, agent)

    assert (result.exit_code, result.decision.kind, len(agent.requests)) == (
        ERROR, "agent_error", 1)
    assert "lock" in result.decision.reason and "removed" in result.decision.reason
    assert files(folder) == on_disk[0]  # not the ledger, not the STOP file, not the lock
    assert load_ledger(ledger_file(folder)).open_step().number == 1


def test_a_lock_rewritten_with_another_record_of_this_same_process_is_not_ours(
        tmp_path: Path) -> None:
    # Same pid, same host, still alive, so the lock looks held: but by another record.
    # Only the comparison with this run's own record sees it.
    folder = project(tmp_path)
    on_disk = []

    def restamp(request: StepRequest) -> StepOutcome:
        path = runs(request.folder) / LOCK_NAME
        record = json.loads(path.read_text())
        assert (record["pid"], record["host"]) == (os.getpid(), socket.gethostname())
        path.write_text(json.dumps({**record, "started_at": "a later start"}))
        on_disk.append(files(folder))
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0)

    agent = Script(restamp, step())
    result = run(folder, agent)

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert f"the goal's lock was taken by pid {os.getpid()}" in result.decision.reason
    assert files(folder) == on_disk[0]  # nothing written, the other record left in place


def test_a_lock_lost_between_steps_is_noticed_before_the_next_step_makes_anything(
        tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    real = loop_module.stop_requested
    calls = []

    def stop_requested(path: Path) -> bool:
        calls.append(path)
        if len(calls) == 2:  # right after step 1's last save
            (runs(folder) / LOCK_NAME).unlink()
        return real(path)

    monkeypatch.setattr(loop_module, "stop_requested", stop_requested)
    agent = Script(step())
    result = run(folder, agent)

    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert result.decision.reason.startswith(
        "checking the lock before step 2: the goal's lock was removed")
    assert not (runs(folder) / "r1" / "step-0002").exists()


def test_a_run_that_lost_its_lock_to_another_leaves_that_runs_ledger_alone(
        tmp_path: Path) -> None:
    # The lock is removed by hand mid-step and a second run starts: it takes the lock,
    # charges the open step, runs its own step and ends. The first run's step then
    # returns; it must not write over what the second run saved.
    folder = project(tmp_path)
    second = {}

    def lose_the_lock(request: StepRequest) -> StepOutcome:
        (runs(request.folder) / LOCK_NAME).unlink()
        second["result"] = run(request.folder, Script(step(ask_the_person, cost=0.5)),
                               caps=None, allotment_usd=1.0, session_ids="B")
        return StepOutcome(state="ok", cost_usd=0.25, tokens=100, seconds=30.0)

    first = run(folder, lose_the_lock, caps=Caps(money_usd=10.0), allotment_usd=1.0)

    assert first.exit_code == ERROR and "lock" in first.decision.reason
    assert second["result"].exit_code == NEEDS_YOU
    saved = load_ledger(ledger_file(folder))
    assert saved == second["result"].ledger
    assert [(r.session_id, r.result, r.cost_usd) for r in saved.records] == [
        ("S-1", "interrupted", 1.0), ("B-1", "ok", 0.5)]


def test_a_lock_that_cannot_be_given_back_ends_with_exit_5_and_says_so(
        tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)

    def cannot_give_back(lock_folder: Path, mine) -> bool:
        raise OSError("read-only file system")

    monkeypatch.setattr("goals.runner.lock.release_lock", cannot_give_back)
    result = run(folder, Script(step(ask_the_person)))

    assert (result.exit_code, result.decision.kind) == (ERROR, "agent_error")
    assert result.decision.reason == ("the goal is waiting on you; giving the lock back failed: "
                                      "read-only file system")
    assert result.ledger.stop_reason == "the goal is waiting on you"  # the run's own reason
    assert load_ledger(ledger_file(folder)) == result.ledger


def test_a_failing_git_command_is_exit_5_not_a_traceback(tmp_path: Path, monkeypatch) -> None:
    # The workspace check asks git with check=True, which raises CalledProcessError, not
    # OSError. Before the first step the run does not start; before a later one it ends.
    folder = project(tmp_path)
    calls = []

    def git_fails_from(first_failing_call: int):
        def check(path: Path):
            calls.append(path)
            if len(calls) >= first_failing_call:
                raise subprocess.CalledProcessError(128, ["git", "branch", "--show-current"],
                                                    stderr="fatal: not a git repository\n")
        return check

    # Said in the loop's own words: the exception's own text differs between Pythons.
    failed = ("a command it ran failed with exit code 128: git branch --show-current "
              "(fatal: not a git repository)")
    monkeypatch.setattr(loop_module, "claim_worktree", git_fails_from(1))
    refused = run(folder, Script(step()))
    assert (refused.exit_code, refused.ledger) == (ERROR, None)
    assert refused.decision.reason == "the run did not start: " + failed

    calls.clear()
    monkeypatch.setattr(loop_module, "claim_worktree", git_fails_from(3))  # before step 2
    agent = Script(step())
    ended = run(folder, agent)
    assert (ended.exit_code, len(agent.requests), ended.ledger.steps) == (ERROR, 1, 1)
    assert ended.decision.reason == "checking the goal before step 2: " + failed


def test_python_running_out_of_stack_while_reading_the_goal_is_said_in_own_words(
        tmp_path: Path, monkeypatch) -> None:
    # Python's words for it differ by version ("maximum recursion depth exceeded" before
    # 3.14, "Stack overflow" from 3.14 on), so the reason uses the loop's own.
    folder = project(tmp_path)
    real = loop_module.read_goal
    reads = []

    def read(*args, **kwargs):
        reads.append(1)
        if len(reads) == 2:
            raise RecursionError("Stack overflow (used 16344 kB) while decoding")
        return real(*args, **kwargs)

    monkeypatch.setattr(loop_module, "read_goal", read)
    result = run(folder, Script(step()))
    assert result.exit_code == ERROR
    assert result.decision.reason == ("reading the goal after step 1: the goal's log could not "
                                      "be read: it is nested too deeply to read")


def disk_full_when_a_step_starts(patch: pytest.MonkeyPatch) -> None:
    real = loop_module.save_ledger

    def save(ledger: Ledger, path: Path) -> None:
        if ledger.open_step() is not None:
            raise OSError("no space left on device")
        real(ledger, path)

    patch.setattr(loop_module, "save_ledger", save)


def disk_full_once_a_step_ran(patch: pytest.MonkeyPatch) -> None:
    real = loop_module.save_ledger

    def save(ledger: Ledger, path: Path) -> None:
        if ledger.records and ledger.open_step() is None:
            raise OSError("no space left on device")
        real(ledger, path)

    patch.setattr(loop_module, "save_ledger", save)


def test_a_step_whose_start_cannot_be_saved_never_runs(tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    agent = Script(step())
    with monkeypatch.context() as patch:
        disk_full_when_a_step_starts(patch)
        result = run(folder, agent)
    assert (result.exit_code, agent.requests) == (ERROR, [])
    assert "starting step 1: no space left on device" in result.decision.reason
    saved = load_ledger(ledger_file(folder))
    assert (saved.steps, saved.spent_usd, saved.stop_reason) == (0, 0.0, result.decision.reason)
    assert saved == result.ledger


def test_a_step_whose_end_cannot_be_saved_is_charged_in_full_at_the_next_start(
        tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    agent = Script(step(decide_something, cost=0.4))
    with monkeypatch.context() as patch:
        disk_full_once_a_step_ran(patch)
        result = run(folder, agent, caps=Caps(money_usd=5.0), allotment_usd=1.0)
    assert (result.exit_code, len(agent.requests)) == (ERROR, 1)
    assert "saving step 1: no space left on device" in result.decision.reason
    assert "the ledger was not saved" in result.decision.reason
    assert result.ledger.spent_usd == 0.4  # the run knew the true cost; the disk did not
    assert load_ledger(ledger_file(folder)).open_step() is not None

    resumed = run(folder, Script(step(ask_the_person, cost=0.1)), caps=None, allotment_usd=1.0,
                  session_ids="R")
    assert resumed.exit_code == NEEDS_YOU
    assert resumed.ledger.records[0].result == "interrupted"
    assert resumed.ledger.records[0].cost_usd == 1.0 >= 0.4


# --- Crash safety ---------------------------------------------------------------------------


class Crash(BaseException):
    """Stands for the process dying: nothing in the loop catches it."""


def crash_after_the_start_is_saved(patch: pytest.MonkeyPatch) -> None:
    real = loop_module.save_ledger

    def save(ledger: Ledger, path: Path) -> None:
        real(ledger, path)
        if ledger.open_step() is not None:
            raise Crash

    patch.setattr(loop_module, "save_ledger", save)


def crash_before_the_closing_save(patch: pytest.MonkeyPatch) -> None:
    real = loop_module.save_ledger

    def save(ledger: Ledger, path: Path) -> None:
        if ledger.records and ledger.open_step() is None:
            raise Crash
        real(ledger, path)

    patch.setattr(loop_module, "save_ledger", save)


def test_what_a_step_spent_is_on_disk_before_the_goal_is_read(tmp_path: Path,
                                                             monkeypatch) -> None:
    # The process dies inside the read of the goal right after a step. The step was
    # already closed with what it reported and saved, so nothing it spent is lost.
    folder = project(tmp_path)
    real = loop_module.read_goal
    reads = []

    def read(*args, **kwargs):
        reads.append(1)
        if len(reads) == 2:  # the read right after step 1
            raise Crash
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(loop_module, "read_goal", read)
        with pytest.raises(Crash):
            run(folder, Script(step(cost=1.5)), caps=Caps(money_usd=5.0), allotment_usd=1.0)
    saved = load_ledger(ledger_file(folder))
    assert (saved.open_step(), saved.records[0].result, saved.spent_usd) == (None, "ok", 1.5)


CRASHES = [
    ("after the start is saved, before the agent runs", crash_after_the_start_is_saved, False),
    ("mid-agent", None, True),
    ("after the agent returned, before the closing save", crash_before_the_closing_save, False),
]


@pytest.mark.parametrize("name, arm, mid_agent", CRASHES, ids=[row[0] for row in CRASHES])
def test_a_crash_leaves_the_step_open_and_the_next_start_charges_its_whole_allotment(
        tmp_path: Path, monkeypatch, name: str, arm, mid_agent: bool) -> None:
    folder = project(tmp_path)
    true_costs = []

    def agent(request: StepRequest) -> StepOutcome:
        decide_something(request.folder)
        true_costs.append(0.4)
        if mid_agent:
            raise Crash
        return StepOutcome(state="ok", cost_usd=0.4, tokens=100, seconds=30.0)

    with monkeypatch.context() as patch:
        if arm is not None:
            arm(patch)
        with pytest.raises(Crash):
            run(folder, agent, caps=Caps(money_usd=5.0), allotment_usd=1.0)
    assert load_ledger(ledger_file(folder)).open_step() is not None
    assert not (runs(folder) / LOCK_NAME).exists()  # in-process, the lock is given back

    again = Script(step(ask_the_person, cost=0.1))
    resumed = run(folder, again, caps=None, allotment_usd=1.0, session_ids="R")

    ledger = resumed.ledger
    assert (resumed.exit_code, ledger.steps) == (NEEDS_YOU, 2)
    assert [r.result for r in ledger.records] == ["interrupted", "ok"]
    assert ledger.records[0].cost_usd == 1.0 >= sum(true_costs)
    assert ledger.spent_usd == pytest.approx(1.1)


def leave_a_step_open(folder: Path, monkeypatch) -> None:
    """A run that dies right after it saved its first step as started."""
    with monkeypatch.context() as patch:
        crash_after_the_start_is_saved(patch)
        with pytest.raises(Crash):
            run(folder, Script(step()), caps=Caps(money_usd=5.0), allotment_usd=1.0)
    assert load_ledger(ledger_file(folder)).open_step() is not None


def test_a_step_left_open_is_handed_to_recover_before_it_is_charged(tmp_path: Path,
                                                                    monkeypatch) -> None:
    folder = project(tmp_path)
    leave_a_step_open(folder, monkeypatch)
    calls = []

    def recover(record, log_folder: Path) -> str:
        calls.append((record, log_folder, load_ledger(ledger_file(folder)).open_step()))
        return "nothing was left running"

    resumed = run(folder, Script(step(ask_the_person)), caps=None, allotment_usd=1.0,
                  session_ids="R", recover=recover)

    ((record, log_folder, open_on_disk),) = calls
    assert (record.number, record.session_id, record.result) == (1, "S-1", None)
    assert log_folder == runs(folder) / "r1" / "step-0001" and log_folder.is_dir()
    assert open_on_disk == record  # not yet charged when recover ran
    ledger = resumed.ledger
    assert (resumed.exit_code, [r.result for r in ledger.records]) == (
        NEEDS_YOU, ["interrupted", "ok"])
    assert ledger.records[0].cost_usd == 1.0
    assert ledger.records[0].detail == "nothing was left running"  # what recover said, kept


def test_recover_is_not_called_when_no_step_was_left_open(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run(folder, Script(step(ask_the_person)))
    calls = []
    run(folder, Script(step()), caps=None, recover=lambda *args: calls.append(args))
    assert calls == []


@pytest.mark.parametrize("error", [RuntimeError("cannot tell"), OSError("not allowed"),
                                   ValueError("not a pid record")],
                         ids=["runtime", "os", "value"])
def test_a_recover_that_fails_keeps_the_run_from_starting_and_charges_nothing(
        tmp_path: Path, monkeypatch, error: Exception) -> None:
    folder = project(tmp_path)
    leave_a_step_open(folder, monkeypatch)
    before = ledger_file(folder).read_bytes()

    def recover(record, log_folder: Path) -> None:
        raise error

    agent = Script(step())
    result = run(folder, agent, caps=None, allotment_usd=1.0, recover=recover)

    assert (result.exit_code, result.decision.kind, agent.requests) == (ERROR, "agent_error", [])
    assert "did not start" in result.decision.reason
    assert "step 1" in result.decision.reason and "Nothing was charged" in result.decision.reason
    assert ledger_file(folder).read_bytes() == before  # the step is still open, uncharged
    assert not (runs(folder) / LOCK_NAME).exists()


# --- Clean-up before the ledger is read ------------------------------------------------------


def test_cleanup_sees_the_runs_folder_before_any_ledger_is_read(tmp_path: Path,
                                                               monkeypatch) -> None:
    folder = project(tmp_path)
    leave_a_step_open(folder, monkeypatch)  # run r1, left open
    seen = []

    def cleanup(runs_folder: Path) -> None:
        seen.append((runs_folder, load_ledger(ledger_file(folder)).open_step() is not None))

    run(folder, Script(step(ask_the_person)), run_id="r2", caps=MONEY, cleanup=cleanup)

    assert seen == [(runs(folder), True)]  # the folder of every run; r1 still uncharged


def test_cleanup_is_called_even_when_the_ledger_then_refuses_the_start(tmp_path: Path) -> None:
    folder = project(tmp_path)
    calls = []
    result = run(folder, Script(step()), caps=None, cleanup=calls.append)  # no caps, no ledger
    assert calls == [runs(folder)]
    assert result.exit_code == ERROR and "needs caps" in result.decision.reason


def test_what_cleanup_says_is_kept_in_the_runs_reason_when_no_step_was_left_open(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    result = run(folder, Script(step(ask_the_person)),
                 cleanup=lambda runs_folder: "run r0 step-0003: stopped the session left running")
    assert result.exit_code == NEEDS_YOU
    assert "stopped the session left running" in result.decision.reason
    assert "stopped the session left running" in load_ledger(ledger_file(folder)).stop_reason


def test_what_cleanup_says_goes_on_the_open_step_it_charges(tmp_path: Path, monkeypatch) -> None:
    folder = project(tmp_path)
    leave_a_step_open(folder, monkeypatch)
    resumed = run(folder, Script(step(ask_the_person)), caps=None, allotment_usd=1.0,
                  cleanup=lambda runs_folder: "run r1 step-0001: stopped it")
    assert resumed.ledger.records[0].detail == "run r1 step-0001: stopped it"
    assert "stopped it" not in resumed.decision.reason  # said once, where it belongs


@pytest.mark.parametrize("error", [RuntimeError("group 7 still has processes"),
                                   ValueError("not a pid record")], ids=["runtime", "value"])
def test_a_cleanup_that_fails_keeps_the_run_from_starting_and_writes_nothing(
        tmp_path: Path, monkeypatch, error: Exception) -> None:
    folder = project(tmp_path)
    leave_a_step_open(folder, monkeypatch)
    before = ledger_file(folder).read_bytes()

    def cleanup(runs_folder: Path) -> None:
        raise error

    agent = Script(step())
    result = run(folder, agent, caps=None, cleanup=cleanup)

    assert (result.exit_code, agent.requests) == (ERROR, [])
    assert "did not start" in result.decision.reason and str(error) in result.decision.reason
    assert ledger_file(folder).read_bytes() == before  # still open, uncharged
    assert not (runs(folder) / LOCK_NAME).exists()


CHILD = """
import os
import sys
from pathlib import Path

from goals.run_loop import run_loop
from goals.runner.ledger import Caps


def agent(request):
    os._exit(137)  # killed mid-step, as by the system: no clean-up of any kind


ticks = iter(range(1000))
run_loop(Path(sys.argv[1]), agent, run_id="r1", caps=Caps(money_usd=2.0),
         clock=lambda: f"tick {next(ticks)}", new_session_id=lambda: "S-child")
"""


def test_a_run_killed_mid_step_is_charged_and_its_lock_taken_over(tmp_path: Path) -> None:
    folder = project(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(SRC)}  # GOALS_HOME is the test's temp one
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(folder)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    _, err = child.communicate(timeout=60)
    assert child.returncode == 137, err
    assert read_lock(runs(folder)).pid == child.pid  # left behind by the dead run
    saved = load_ledger(ledger_file(folder))
    assert (saved.steps, saved.open_step().session_id) == (1, "S-child")

    resumed = run(folder, Script(step()), caps=None)

    # The open step was charged all the run had left, so the run is at its cap.
    ledger = resumed.ledger
    assert (resumed.exit_code, ledger.steps, ledger.spent_usd) == (CAP_HIT, 1, 2.0)
    assert [r.result for r in ledger.records] == ["interrupted"]
    assert not (runs(folder) / LOCK_NAME).exists()  # taken over from the dead pid, given back


# --- Starting again after each kind of end --------------------------------------------------

def ctrl_c(request: StepRequest) -> StepOutcome:
    raise KeyboardInterrupt


def the_final_save_fails(patch: pytest.MonkeyPatch) -> None:
    real = loop_module.save_ledger

    def save(ledger: Ledger, path: Path) -> None:
        if ledger.stop_reason is not None:
            raise OSError("no space left on device")
        real(ledger, path)

    patch.setattr(loop_module, "save_ledger", save)


ask_stop = step(lambda f: request_stop(runs(f)))


def stopped_mid_step(cost: float | None) -> Action:
    """An agent whose session was stopped because the stop file appeared while it ran."""

    def act(request: StepRequest) -> StepOutcome:
        request_stop(runs(request.folder))
        return StepOutcome(state="stopped", cost_usd=cost, tokens=None, seconds=5.0)

    return act

RESUMES = [
    # name, first run's step, its caps, what goes wrong in it, what happens between, first
    # exit, then exit, then steps
    ("done: reports done at once", step(accept_current_phase), MONEY, None, None, DONE, DONE, 0),
    ("needs you: still needs you", step(ask_the_person), MONEY, None, None, NEEDS_YOU,
     NEEDS_YOU, 0),
    ("needs you, answered: goes on", step(ask_the_person), MONEY, None, the_person_answers,
     NEEDS_YOU, NEEDS_YOU, 1),
    ("cap: stops again at once", step(), Caps(money_usd=0.5), None, None, CAP_HIT, CAP_HIT, 0),
    ("stuck on stalls: stops again at once", step(), Caps(money_usd=10.0, max_stalled_steps=3),
     None, None, STUCK, STUCK, 0),
    ("stuck on reviews: stops again at once", step(fail_a_review),
     Caps(money_usd=10.0, max_failed_reviews=2), None, None, STUCK, STUCK, 0),
    ("error: not blamed for the old failure, goes on", step(state="error"), MONEY, None, None,
     ERROR, NEEDS_YOU, 1),
    ("stopped by the stop file: goes on, the file was removed", ask_stop, MONEY, None, None,
     STOPPED, NEEDS_YOU, 1),
    ("a step stopped at your request, its cost known: goes on", stopped_mid_step(0.25),
     MONEY, None, None, STOPPED, NEEDS_YOU, 1),
    ("a step stopped at your request, its cost unknown: the step used up the cap",
     stopped_mid_step(None), MONEY, None, None, STOPPED, CAP_HIT, 0),
    ("stopped by Ctrl-C: the open step uses up the cap", ctrl_c, MONEY, None, None, STOPPED,
     CAP_HIT, 0),
    ("stopped, but its final save failed: the file is still there, stops again", ask_stop,
     MONEY, the_final_save_fails, None, STOPPED, STOPPED, 0),
]


@pytest.mark.parametrize("name, action, caps, arm, between, first_code, then_code, then_steps",
                         RESUMES, ids=[row[0] for row in RESUMES])
def test_starting_again_after_each_kind_of_end(tmp_path: Path, monkeypatch, name: str,
                                               action: Action, caps: Caps, arm, between,
                                               first_code: int, then_code: int,
                                               then_steps: int) -> None:
    folder = git_project(tmp_path)
    the_person_said_yes(folder)  # as after an attended first phase, so phases can be accepted
    with monkeypatch.context() as patch:
        if arm is not None:
            arm(patch)
        first = run_catching_ctrl_c(folder, Script(action), caps=caps)
    assert first.exit_code == first_code
    if between is not None:
        between(folder)

    again = Script(step(ask_a_blocking_decision))
    resumed = run(folder, again, caps=None, session_ids="R")

    assert (resumed.exit_code, len(again.requests)) == (then_code, then_steps)
    ledger = resumed.ledger
    assert ledger.steps == first.ledger.steps + then_steps
    assert (ledger.caps, ledger.log_start) == (caps, first.ledger.log_start)
    assert ledger.stop_reason == resumed.decision.reason
    assert load_ledger(ledger_file(folder)) == ledger


# --- Determinism ----------------------------------------------------------------------------


def test_the_same_script_caps_clock_and_ids_give_the_same_ledger_file(tmp_path: Path) -> None:
    saved = []
    for name in ("one", "two"):
        folder = git_project(tmp_path / name)
        the_person_said_yes(folder)
        script = Script(step(decide_something), step(accept_current_phase, cost=0.1),
                        step(ask_the_person, cost=0.05))
        result = run(folder, script, caps=Caps(money_usd=3.0, tokens=10_000, active_hours=1.0,
                                               step_minutes=5, max_failed_reviews=2,
                                               max_stalled_steps=4))
        assert result.exit_code == NEEDS_YOU
        saved.append(ledger_file(folder).read_bytes())
    assert saved[0] == saved[1]
    assert json.loads(saved[0])["steps"] == 3
