"""The loop of an unattended run: start agent steps one after another until a rule says stop.

    result = run_loop(folder, agent, run_id="r1", caps=Caps(money_usd=5.0),
                      clock=..., new_session_id=...)
    raise SystemExit(result.exit_code)

`goals run --unattended` (`goals.run_command`) is its only caller. The agent is
any callable that takes a `StepRequest` and returns a `decide.StepOutcome`: for Claude
Code, `goals.run_claude.claude_agent`; no Codex agent is built. Every time and session
id comes from the `clock` and `new_session_id` passed in, never from this module, so
the same agent, caps, clock and ids give the same ledger file, byte for byte.

Where a run keeps its files, in the goal's own folder (`.agent-workflow/goals/<goal id>/`,
which git already ignores):

    runs/runner.lock               the lock: one run at a time per goal
    runs/STOP                      a stop request, per goal
    runs/<run id>/ledger.json      the run's ledger
    runs/<run id>/waiting.md       what is asked and how to answer, when it waits on you
    runs/<run id>/step-0001/       an empty folder for step 1's own records, and so on

Starting a run again with the same run id resumes it. A new run id starts a new run,
with new caps, counting from where the goal's log is then.

The order of work:

1. Check that `GOALS_UNATTENDED` is set here (see below), the run id and any
   allotment given; find the goal (`find_goal`) and check its workspace. A run
   refused here writes nothing.
2. Take the goal's lock (`hold_lock`). Then load the run's ledger, or create it when
   there is none: a new run needs caps, and its `log_start` is the goal log's length
   now. Caps are fixed when the run is created: a start with other caps is refused, a
   start with none uses the saved ones. A `log_start` past the end of the log is
   refused. None of these refusals writes a file, but one may leave an empty `runs/`
   folder behind: taking the lock makes it.
3. Hand the goal's `runs/` folder to `cleanup`, when one is given, before any ledger is
   read: it sees every run's steps, so it can stop a session that any run that died
   left running (for Claude Code, `run_claude.stop_leftover_sessions`). When a crash left
   a step of this run open, hand it to `recover` too, when one is given, then charge it
   its whole allotment (`charge_interrupted`). Forget why the run last ended, and save.
   A `cleanup` or `recover` that raises keeps the run from starting, with nothing
   charged and nothing written. What they say is kept: on the step charged, or, with no
   step open, in the reason the run ends with.
4. Before each step: the stop file, then find the goal again and check its workspace,
   read it, and `decide`. Before the first step a start runs, an old `waiting.md` is
   removed. A step: note the replies the goal's log holds; `start_step` and save, before
   the agent runs; run
   the agent; close the step with the figures it reported and save, before the goal
   is read, so a read that fails cannot lose what it spent; read the goal; update the
   stall count and failed reviews and save; `decide` with the step's outcome. Between the
   two saves, and also when the agent raised or was interrupted, the tripwire: a reply the
   step added that the run did not deliver ends the run with exit 5 (`_Run._tripwire`),
   once the run has undone what was closed and accepted since its last check
   (`_Run._undo`). Any error while reading the goal (a log the engine cannot replay raises
   `KeyError`, say) ends the run with exit 5 and a reason.
5. At the end: save the ledger with `stop_reason`; when that save worked, write
   `waiting.md` if the goal waits on you (with the text `waiting` gives, through a temp
   file and a rename, private to you), or remove it if the goal does not, and when the
   run stopped on a stop file, remove that, so the next start is not stopped at once;
   give the lock back. A run that never read the goal leaves `waiting.md` as it was.

The lock is read again before each step and before every save. When it no longer
holds this run's record (removed by hand, or taken by another run), the run ends at
once with exit 5 and writes nothing more, not even its final ledger or the stop file:
another run may own the ledger now. It does not give back a lock that is not its own.

The workspace check is the first thing `goals check` does: `runtime.claim_worktree`.
The goal's folder must still exist, and a goal on a git branch must still have that
branch checked out. It writes nothing: it reads the goal's log and asks git two
questions (`rev-parse --show-toplevel`, `branch --show-current`). `goals check` goes on
to write the goal's dashboard, so the loop calls only `claim_worktree`. A folder moved
or a branch switched ends the run before the next step, instead of sending the agent
into commands that fail.

Unattended. Every step's request carries `GOALS_RUNNER_STEP=1` (the reply hook then
records nothing the runner types), `GOALS_IN_RUN=1` (`goals run` then refuses to start,
resume or answer a run there) and `GOALS_UNATTENDED=1` (`gates.UNATTENDED_ENV`): with
nobody watching, the engine is stricter. A check that was never run (a manual
one) or that always passes does not count, and the first phase cannot be accepted
without the person's yes on record. The loop reads the goal between steps, so it must
read it the way its agents do: it does not start unless `GOALS_UNATTENDED` is set in
its own process. It never sets it, nor changes its environment in any way; the
command that starts it (`goals.run_command`) does. Today the setting does not change who
the goal waits on, only what the engine accepts; requiring it keeps the two reads from
drifting apart if that changes. A reply step carries `GOALS_IN_RUN` and
`GOALS_UNATTENDED`, not `GOALS_RUNNER_STEP` (see "Your reply").

Allotments. A step may spend all the run has left under its money cap and its token
cap (None for a kind with no cap), unless the caller passes its own allotment, which
is cut to what is left. A step's clock is `step_minutes`, cut to the active time
left; None when the caps set no `step_minutes`. A step cut off by a crash is charged
its whole allotment, so with no allotment passed a crash charges everything the run
had left, and the run ends at its cap the next time it starts. The command passes a
share of each cap (`run_command.DEFAULT_LIMITS`), so a crash charges one share.

A stop file is checked before each step and right after one. Each step's request also
carries `should_stop`, which looks for it, so an agent can stop its session while it
runs and report the step as `stopped`; the decision core treats that as a stop too,
even when the file is gone by then. The run that honours a stop ends with exit 130 and
removes the file only after its final ledger is saved; if that save fails, the file
stays and the reason says so. A run that ends for any other reason
(Ctrl-C included) leaves a stop file in place, and the next start honours it. A stop
file left from before is honoured the same way when a run starts.

Every expected failure ends the run with exit 5 (kind `agent_error`) and a plain
reason, never a traceback: `GOALS_UNATTENDED` is not set, the goal cannot be found
or its workspace is wrong, a git command fails, the ledger is damaged or does not fit
the goal's log, the caps are bad or differ from the saved ones, another run holds the
lock, a save fails, the clock or the session id source gives anything but a non-empty
text (the clock is checked before the lock is taken, since the lock keeps the time),
or the agent raises or returns something other than a good `StepOutcome`: its state
must be text, its session id and detail text or None, its tokens a whole number or
None, and no figure a whole number too big for a float. An agent that fails like that
leaves its step open, so the next start charges it its whole allotment and never also
what a bad outcome said. When saving a step as started
fails, the step was never recorded, so its agent does not run. If the lock cannot be
given back, the run ends with exit 5 too, and the reason gives both the run's own
reason and the error; the saved ledger keeps the run's own reason.

Your reply (`reply`). It is checked before anything (`check_reply`), then the start goes
exactly as any other, lock, clean-up and charging a step a crash left open included. It
is sent only when the decision before the first step is "needs you"; otherwise the run
ends at once, sends nothing, and says why, with exit 1 (kind `refused`): the goal waits
on the agent, a cap is reached, it is done, stuck, or a stop was asked for (the stop file
is left for the next start). Where it goes is `run_state.reply_route`: to the session
that asked, when that session is one of this run's ledger's, resumed under its own id
(`resume_session_id`) without `GOALS_RUNNER_STEP`, so the reply hook records your words,
and with what the ledger charged that session so far (`ledger.session_spend`), since it
reports running totals since that session began; or, when no question is open (a decision waits),
to a new session with `REPLY_NOTE`. Otherwise it is refused: answer in an attended session.
After it the run goes on with fresh sessions, as always.

A question you answered that the agent has not closed yet reads as waiting on the agent
(`run_state.read_run_state`), so a start then neither asks you again nor sends a reply
twice: a reply is refused as already recorded, and each normal step's request carries a
note quoting your words, with what to do with them: close the question citing them if
they say yes, act on them and leave it open if they say no or ask for a change.

Ctrl-C while the agent runs (`KeyboardInterrupt` from the agent call) ends the run as
stopped, exit 130: the ledger is saved with a reason saying the step was left open,
and the next start charges that step its whole allotment. Nothing else that ends the
process, such as `SystemExit`, is caught; the lock is still given back on the way out.

The folder is made absolute first, so the agent and its log folder get absolute paths.
A step's log folder is made without its parents, so a goal folder that is gone is not
made again.

Not tested here: a real session that takes your reply (resumed, with its hook recording
your words: seen in paid runs on tiny goals; see docs/unattended-runs.md).
Stopping a real session while it runs, stopping one a dead run left running, and the
plugin and hook checks are tested with the Claude Code adapter (`goals.run_claude`, in
tests/test_run_claude.py).
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from functools import partial
from pathlib import Path

from goals.checkpoint_workflows import record_checkpoint
from goals.checkpoints import (
    COMPLETE_CHECKPOINT_STATUSES,
    MAX_USER_MESSAGE_CHARS,
    is_automatic_notice,
    is_user_checkpoint,
    reply_as_recorded,
)
from goals.gates import IN_RUN_ENV, UNATTENDED_ENV, unattended_run
from goals.models import CheckpointStatus, Event, EventType, GoalSnapshot, PhaseStatus
from goals.phase_workflows import start_phase
from goals.run_state import (
    AnsweredQuestion,
    RecordedReply,
    answered_in,
    answered_questions,
    event_offset,
    find_goal,
    one_line,
    read_goal,
    recorded_replies,
    reply_route,
)
from goals.runner.decide import (
    EXIT_AGENT_ERROR,
    EXIT_REFUSED,
    EXIT_STOPPED,
    Decision,
    RunState,
    StepOutcome,
    close_with_outcome,
    count_progress,
    decide,
)
from goals.runner.ledger import (
    Caps,
    Ledger,
    StepRecord,
    charge_interrupted,
    load_ledger,
    save_ledger,
    session_spend,
    start_step,
)
from goals.runner.lock import (
    LOCK_NAME,
    RUNS_FOLDER,
    TAKEOVER_NAME,
    LockError,
    LockOwner,
    hold_lock,
    read_lock,
)
from goals.runner.stop import STOP_NAME, clear_stop, stop_requested
from goals.runtime import (
    append_event,
    claim_worktree,
    held_to_research,
    load_active_snapshot,
)
from goals.storage import EventStore, GoalsError, derive_snapshot

#: The prompt of every step, unless the caller gives the first step of a start another.
NEXT_PROMPT = "/goals:next"
#: Set in every step's environment but a reply step's, so the reply hook records nothing the
#: runner types. The same name as `agent_hooks.RUNNER_STEP_ENV`, written out: views do not
#: import hooks.
RUNNER_STEP_ENV = "GOALS_RUNNER_STEP"
#: Set in every step's environment, a reply step's included, and so in everything a step
#: starts: `goals run` refuses to start, resume or answer a run where it (or
#: `RUNNER_STEP_ENV`) is set, so a session cannot start a run of its own that spends past
#: this one's cap. Its own variable, because a reply step must drop `RUNNER_STEP_ENV`.
#: Defined in `goals.gates`; `goals.runtime.in_a_run` reads it too: a step needs no budget of its own.
LEDGER_NAME = "ledger.json"
#: Beside the ledger when the run ends waiting on you: what is asked and how to answer.
WAITING_NAME = "waiting.md"
#: How the reason of a run the tripwire stopped begins, in its saved ledger too: such a run is
#: never started again (see `_Run._tripwire`).
TRIPPED = "Stopped by the reply check: "
#: How to go on after the tripwire, for its reason and the refusals that follow it.
AFTER_A_TRIP = ("The run has asked the questions again and reopened the phases itself, as far as "
                "its reason says. If a reply that is not the person's still counts, put the "
                "question to them again by hand (`goals checkpoint record <phase> <checkpoint> "
                "--status needs_user`: replies recorded before that stop counting). Then start "
                "a new run id: it counts the replies recorded before it starts as already there")
#: Added to the system prompt of the fresh session that gets your reply when no session
#: asked (what the goal waits on is a decision or another item that `goals brief` lists). That session
#: carries GOALS_RUNNER_STEP, so the reply hook records nothing: the agent records it.
#: The most of the person's words the note for an answered question quotes: the reply
#: hook's own limit, so a reply the hook recorded is quoted whole.
REPLY_QUOTE_CHARS = MAX_USER_MESSAGE_CHARS
REPLY_NOTE = ("The message above is the person's reply to the question or decision that "
              "`goals brief` lists as waiting on them. Record their answer with the goals "
              "command for that kind of item, then go on to the next step as `/goals:next` "
              "says.")

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
#: Names a run's folder may not take, in any case: on a file system that ignores case,
#: a run named "stop" would be the stop file.
_TAKEN = {name.lower() for name in (STOP_NAME, LOCK_NAME, TAKEOVER_NAME)}
#: What an expected failure raises: the engine's errors, a bad or damaged value, the
#: file system, a git command that fails (the workspace check asks git with check=True).
#: Anything else is a bug and is raised.
_FAILURES = (GoalsError, ValueError, OSError, subprocess.SubprocessError)
_STOPPED = Decision("stopped", "stopped by you", EXIT_STOPPED)


class _LockLost(Exception):
    """The goal's lock no longer holds this run's record. Another run may own the ledger
    now, so the run writes nothing more: not the ledger, not the stop file."""


def _never_stop() -> bool:
    return False


@dataclass(frozen=True)
class StepRequest:
    """What the loop hands the agent for one step."""

    number: int  # the step's number in the run, from 1
    prompt: str
    folder: Path  # where the agent works: the folder the run was started in
    session_id: str  # a new id for every step, from the loop's id source
    allotment_usd: float | None  # the most the step may spend; None: money has no cap
    allotment_tokens: int | None  # likewise for tokens
    seconds: float | None  # the step's clock; None when the caps set no step_minutes
    log_folder: Path  # an empty folder the loop made for this step's own records
    env: dict[str, str] = field(default_factory=dict)  # added to the agent's environment
    # True once you have asked the run to stop (the stop file is there). An agent may ask
    # it while its session runs, stop the session, and report the step as "stopped".
    should_stop: Callable[[], bool] = field(default=_never_stop, compare=False, repr=False)
    # A step that delivers your reply to the session that asked resumes it: this is that
    # session's id (then also `session_id`), and `prompt` is your reply. None: a new session.
    resume_session_id: str | None = None
    note: str | None = None  # added to the session's system prompt; None: nothing added
    # For a resumed session, what the ledger charged for it so far (`ledger.session_spend`):
    # it reports totals since it began, earlier runs included, so the step is charged what they grew
    # by. None: not known, so the step is charged its whole allotment of that kind.
    prior_usd: float | None = None
    prior_tokens: int | None = None


#: The agent: runs one step and says how it ended. Anything it raises ends the run.
Agent = Callable[[StepRequest], StepOutcome]
#: Called with a step a crash left open and that step's log folder, before the step is
#: charged: for an adapter to stop a session the dead run left running. Text it returns
#: is kept on the step charged; anything it raises keeps the run from starting.
Recover = Callable[[StepRecord, Path], object]
#: Called with the goal's `runs/` folder once the lock is held, before any ledger is read:
#: for an adapter to stop sessions any earlier run of the goal left running, whatever its
#: run id. Text it returns is kept (see `Recover`); anything it raises keeps the run from
#: starting.
Cleanup = Callable[[Path], object]


#: Called with the goal's folder and the run's ledger when a run ends waiting on you; the
#: text it returns is saved as `waiting.md` beside the ledger. Anything it raises is said in
#: the run's reason, and no file is written.
Waiting = Callable[[Path, Ledger], str]


@dataclass(frozen=True)
class RunResult:
    decision: Decision  # why the run ended; never "continue"
    ledger: Ledger | None  # None when the run did not start
    ledger_path: Path | None  # None when no goal was found
    waiting_path: Path | None = None  # the `waiting.md` this run wrote, if it wrote one

    @property
    def exit_code(self) -> int:
        code = self.decision.exit_code
        return EXIT_AGENT_ERROR if code is None else code


def run_loop(
    folder: Path,
    agent: Agent,
    *,
    run_id: str,
    caps: Caps | None,
    clock: Callable[[], str],
    new_session_id: Callable[[], str],
    goal_id: str | None = None,
    first_prompt: str = NEXT_PROMPT,
    allotment_usd: float | None = None,
    allotment_tokens: int | None = None,
    recover: Recover | None = None,
    cleanup: Cleanup | None = None,
    reply: str | None = None,
    waiting: Waiting | None = None,
) -> RunResult:
    """Run the goal in `folder` step by step until a rule says stop, and say why it stopped.

    `caps` are required for a new run; None resumes a saved run with its own caps.
    `first_prompt` is the prompt of the first step this call runs, resumed or not;
    whether anything but `/goals:next` serves better there is not known yet. The
    allotments, when given, are each step's share, cut to what the caps leave; by
    default a step may spend all that is left. `cleanup`, when given, sees the goal's
    `runs/` folder before any ledger is read, and `recover` a step a crash left open
    before it is charged. `reply`, your answer, is sent as the first step, and only while
    the goal waits on you (see "Your reply" in the module notes). `waiting`, when given,
    writes `waiting.md` when the run ends waiting on you. See the module notes for the
    order of work, the files, and what each failure does.
    """
    folder = Path(os.path.abspath(folder))  # the agent and its log folder get absolute paths
    try:
        if not unattended_run():
            raise ValueError(
                f"set {UNATTENDED_ENV}=1 in this process's environment first. Its agents run "
                "unattended, and the loop must read the goal between steps the same way they "
                "do; the loop does not set it itself")
        check_run_id(run_id)
        if reply is not None:
            reply = check_reply(reply)
        _check_allotment("money", allotment_usd, whole=False)
        _check_allotment("token", allotment_tokens, whole=True)
        if caps is not None:
            caps.validate()
        with _reading_the_goal():
            goal_dir = find_goal(folder, goal_id)
            claim_worktree(folder)
        started_at = _check_time(clock())  # before the lock, which keeps it
    except _FAILURES as exc:
        return RunResult(_not_started(exc), None, None)
    run = _Run(folder=folder, goal_dir=goal_dir, run_id=run_id, agent=agent, clock=clock,
               new_session_id=new_session_id, first_prompt=first_prompt,
               allotment_usd=allotment_usd, allotment_tokens=allotment_tokens,
               recover=recover, cleanup=cleanup, reply=reply, waiting=waiting)
    result: RunResult | None = None
    try:
        with hold_lock(run.runs, started_at=started_at) as mine:
            result = run.go(caps, mine)
    except LockError as exc:
        return RunResult(_not_started(exc), None, run.path)
    except OSError as exc:  # giving the lock back failed; the run itself caught its own
        if result is None:
            raise
        reason = f"{result.decision.reason}; giving the lock back failed: {exc}"
        return replace(result, decision=_error(reason))
    return result


@dataclass
class _Run:
    folder: Path
    goal_dir: Path
    run_id: str
    agent: Agent
    clock: Callable[[], str]
    new_session_id: Callable[[], str]
    first_prompt: str
    allotment_usd: float | None
    allotment_tokens: int | None
    recover: Recover | None
    cleanup: Cleanup | None
    reply: str | None
    waiting: Waiting | None
    ledger: Ledger | None = None  # what the run knows; saved after each change
    notes: list[str] = field(default_factory=list)  # what cleanup and recover said, not yet kept
    where: str = "starting"  # what the run was doing, for the reason of a failure
    mine: LockOwner | None = None  # the lock record this run wrote
    ended_on_stop_file: bool = False
    # Whether the goal waited on you at the last decision; None until the run reads it.
    waits_on_you: bool | None = None
    # The replies in the goal's log the run has accounted for: those there when this call
    # started, then what the tripwire saw after each step. See `_tripwire`.
    seen: list[RecordedReply] = field(default_factory=list)
    # What the goal had closed and accepted at that same point. See `_undo`.
    settled: _Settled | None = None
    went_on: bool = False  # a step began, so an old waiting.md was removed

    @property
    def runs(self) -> Path:
        return self.goal_dir / RUNS_FOLDER

    @property
    def path(self) -> Path:
        return self.runs / self.run_id / LEDGER_NAME

    def go(self, caps: Caps | None, mine: LockOwner) -> RunResult:
        """The run, once it holds the lock."""
        self.mine = mine
        try:
            self._clean_up()
            opened = self._open(caps)
            self._recover(opened)
            ledger = replace(self._charge(opened), stop_reason=None)
            self._save(ledger)
            self.settled = self._settled()  # before the replies, as in `_read`
            self.seen = self._replies()  # replies from before this call are not the run's
        except (*_FAILURES, _LockLost) as exc:
            return RunResult(_with_notes(_not_started(exc), self.notes), None, self.path)
        self.ledger = ledger
        try:
            decision = self._steps()
        except _LockLost as exc:
            return RunResult(_error(f"{self.where}: {exc}"), self.ledger, self.path)
        except _FAILURES as exc:
            decision = _error(f"{self.where}: {exc}")
        return self._end(decision)

    def _open(self, caps: Caps | None) -> Ledger:
        """The run's ledger: the saved one, or a new one. Raises ValueError to refuse."""
        if not os.path.lexists(self.path):  # a broken link is refused below, not replaced
            if caps is None:
                raise ValueError("a new run needs caps: at least a money or a token cap")
            with _reading_the_goal():
                return Ledger(caps=caps, log_start=event_offset(self.goal_dir))
        try:
            ledger = load_ledger(self.path)
        except (ValueError, OSError, RecursionError) as exc:
            raise ValueError(f"the run's ledger {self.path} cannot be used: "
                             f"{_ledger_problem(exc)}") from exc
        if (ledger.stop_reason or "").startswith(TRIPPED):
            raise ValueError(f"run {self.run_id} was stopped by the reply check, so it is not "
                             f"started again. Check the replies in "
                             f"{self.goal_dir / 'events.jsonl'}. {AFTER_A_TRIP}")
        if caps is not None and caps != ledger.caps:
            changed = ", ".join(f"{f.name}: {getattr(ledger.caps, f.name)!r} saved, "
                                f"{getattr(caps, f.name)!r} given" for f in fields(Caps)
                                if getattr(ledger.caps, f.name) != getattr(caps, f.name))
            raise ValueError(f"a run's caps are fixed when it is created, and these differ "
                             f"({changed}). Start it again with no caps to use its own, or "
                             "start a new run under another run id.")
        with _reading_the_goal():
            size = event_offset(self.goal_dir)
        if ledger.log_start > size:
            raise ValueError(f"the run began at event {ledger.log_start} of the goal's log, but "
                             f"the log holds {size} events now: the ledger {self.path} does not "
                             "belong to this goal's log")
        return ledger

    def _clean_up(self) -> None:
        """Hand the goal's runs folder to `cleanup`, before any ledger is read. GoalsError
        when it fails: the run must not start a session while an old one may still run."""
        if self.cleanup is None:
            return
        try:
            said = self.cleanup(self.runs)
        except Exception as exc:  # noqa: BLE001 - any failure of cleanup keeps the run from starting
            raise GoalsError(
                f"looking for sessions earlier runs of this goal left running failed "
                f"({type(exc).__name__}: {exc}). Nothing was charged. Deal with what it names, "
                "then start again") from exc
        self._note(said)

    def _recover(self, ledger: Ledger) -> None:
        """Hand a step a crash left open to `recover`, before it is charged. GoalsError when
        recover fails: the run must not start a session while the old one may still run."""
        step = ledger.open_step()
        if step is None or self.recover is None:
            return
        try:
            said = self.recover(step, self._step_folder(step.number))
        except Exception as exc:  # noqa: BLE001 - any failure of recover keeps the run from starting
            raise GoalsError(
                f"step {step.number} was left open by a run that ended early, and looking for "
                f"a session it left running failed ({type(exc).__name__}: {exc}). Nothing was "
                "charged. Stop that session by hand if it still runs, then start again") from exc
        self._note(said)

    def _note(self, said: object) -> None:
        if isinstance(said, str) and said.strip():
            self.notes.append(said.strip())

    def _charge(self, ledger: Ledger) -> Ledger:
        """Charge a step a crash left open, keeping what cleanup and recover said on it."""
        if ledger.open_step() is None:
            return ledger
        detail = "; ".join(self.notes) or None
        self.notes = []
        return charge_interrupted(ledger, detail=detail)

    def _step_folder(self, number: int) -> Path:
        return self.runs / self.run_id / f"step-{number:04d}"

    def _steps(self) -> Decision:
        """Step after step until a decision other than continue. Raises on a failure."""
        prompt, reply = self.first_prompt, self.reply
        while True:
            number = self.ledger.steps + 1
            self.where = f"checking the lock before step {number}"
            self._check_lock()
            if stop_requested(self.runs):
                if reply is not None:  # the stop file stays for the next start to honour
                    return _refused(f"a stop was asked for (the stop file {self.runs / STOP_NAME} "
                                    "is there). Remove it to send your reply, or go on with "
                                    "--resume to honour it")
                self.ended_on_stop_file = True
                return _STOPPED
            self.where = f"checking the goal before step {number}"
            self._check_goal()
            before, replies, settled = self._read()
            wrong = _unexpected_replies(self.seen, replies, None)
            if wrong is not None:
                return self._tripped(f"before step {number}", wrong)
            self.settled = settled
            decision = decide(self.ledger, before, False)
            self.waits_on_you = decision.kind == "needs_you"
            plan = None
            if reply is not None:
                plan = self._reply_plan(decision, reply)
                if isinstance(plan, Decision):
                    return plan
                prompt, reply = reply, None
            elif decision.exit_code is not None:
                return decision
            self.where = f"starting step {number}"
            self._clear_waiting()
            request = self._start(number, before, prompt, plan)
            self.waits_on_you = None  # unknown until the goal is read after the step
            prompt = NEXT_PROMPT
            try:
                outcome = self.agent(request)
                problem = _outcome_problem(outcome)
                if problem:
                    raise TypeError(problem)
            except KeyboardInterrupt:
                return self._tripwire_after_an_end(number, request, Decision(
                    "stopped", f"interrupted by you (Ctrl-C) during step {number}; step "
                    f"{number} is left open and is charged its whole allotment when the run "
                    "starts again", EXIT_STOPPED))
            except Exception as exc:  # noqa: BLE001 - any failure of the agent ends the run
                return self._tripwire_after_an_end(number, request, _error(
                    f"the agent failed in step {number} ({type(exc).__name__}: {exc}); the "
                    "step stays open and is charged its whole allotment when the run starts "
                    "again"))
            # What the step spent is known now: save it before the goal is read, so a
            # read that fails cannot lose it. Kept even if the save fails, for the end.
            self.where = f"saving step {number}"
            self.ledger = close_with_outcome(self.ledger, outcome)
            self._save(self.ledger)
            self.where = f"reading the goal after step {number}"
            # The state and the replies are from one read: the tripwire and the state agree.
            after, replies, settled = self._read()
            tripped = self._tripwire(number, replies, request)
            if tripped is not None:
                return tripped
            self.settled = settled
            self.where = f"saving step {number}"
            self.ledger = count_progress(self.ledger, before, after, outcome)
            self._save(self.ledger)
            stop = stop_requested(self.runs)
            decision = decide(self.ledger, after, stop, outcome)
            self.waits_on_you = decision.kind == "needs_you"
            self.ended_on_stop_file = stop  # a stop request wins over every other rule
            if decision.exit_code is not None:
                return decision

    def _replies(self) -> list[RecordedReply]:
        with _reading_the_goal():
            return recorded_replies(self.goal_dir)

    def _tripwire(self, number: int, after: list[RecordedReply], request: StepRequest,
                  otherwise: Decision | None = None) -> Decision | None:
        """Whether step `number` left a reply in the goal's log that the run did not deliver.

        Every step is checked, however it ended. A step that delivers no reply may add none;
        a step that resumes the asking session with your reply may add exactly that one, in
        your words (or the hook's shortened form of them) and from that session. One that
        adds none is not wrong by itself: a resumed session's hook recorded the reply as
        seen in paid runs on tiny goals, but that is not relied on, and the question then
        stays open. Anything else ends the run
        with exit 5: a session can record words as yours (`goals hooks user-prompt`, or by
        clearing GOALS_RUNNER_STEP), so the person must look. `otherwise`, the decision the
        step's end gave, is returned when nothing is wrong, and kept in the reason when
        something is.

        The replies are compared with those the run has accounted for (`seen`): the ones
        there when this call started, then what this check saw after each step. So a reply
        recorded between two steps (by a process a session left running, say) is caught
        too, by the check before the next step. When nothing is wrong, `seen` moves on to
        `after`."""
        wrong = _unexpected_replies(self.seen, after, request)
        if wrong is None:
            self.seen = after
            return otherwise
        return self._tripped(f"during step {number}", wrong, otherwise)

    def _tripwire_after_an_end(self, number: int, request: StepRequest,
                               ended: Decision) -> Decision:
        """The tripwire for a step that was interrupted or whose agent raised: `ended` is
        kept, with a note, when the replies cannot be read."""
        try:
            after = self._replies()
        except (*_FAILURES, _LockLost) as exc:
            return replace(ended, reason=f"{ended.reason}; the replies could not be checked "
                                         f"after it ({exc})")
        return self._tripwire(number, after, request, ended)

    def _tripped(self, when: str, wrong: str, otherwise: Decision | None = None) -> Decision:
        reason = (f"{TRIPPED}a reply was recorded {when} that the run did not deliver "
                  f"({wrong}), so it may not be the person's, and this run is not started "
                  f"again. Check the replies in {self.goal_dir / 'events.jsonl'} (its "
                  f"user_message_recorded events). {AFTER_A_TRIP}. {self._undo()}")
        if otherwise is not None:
            reason += f"; also, {otherwise.reason}"
        return _error(reason)

    def _undo(self) -> str:
        """Undo what was settled since the last point the run trusts, once the tripwire
        tripped, and say in a sentence what was undone. Never raises on a failure: the
        sentence then says what to do by hand.

        That point is the last read the tripwire passed (`settled`), or the start of this
        call. Each phase accepted since is started again, and each question closed or
        answered since is put to the person again, both with the engine's own commands, so
        the log only grows and the replies in it stop counting. The latest phase comes
        first: the goal is then left at the earliest one, and a question of a reopened phase
        is asked while the goal is at that phase, as the engine wants for some. One that
        fails does not keep the rest from being undone."""
        try:
            self._check_lock()
            with _reading_the_goal():
                self._find_again()  # the engine's commands act on the goal `folder` leads to
                events = EventStore(self.goal_dir).read_events()
                snapshot = derive_snapshot(events)
                now = _settled_in(events, snapshot)
        except (*_FAILURES, _LockLost) as exc:
            return (f"The run could not undo what was closed and accepted since its last check "
                    f"({exc}): by hand, also reopen each phase accepted since then "
                    "(`goals phase start <phase>`)")
        accepted = _changed(self.settled.accepted, now.accepted)
        questions = _changed(self.settled.questions, now.questions)
        todo: list[tuple[str, str, Callable[[], object]]] = []  # command, what it does, call
        if self.settled.research and not now.research:
            # The yes that allowed it is asked again below, so the change it allowed goes too.
            # First, because becoming research ends any change-kind question already open.
            todo.append(("goals assess kind research", "made the goal research again",
                         partial(_record_kind, self.folder, "research")))
        for phase in reversed(snapshot.phases):
            name = one_line(phase.phase_id)
            if phase.phase_id in accepted:
                todo.append((f"goals phase start {name}", f"reopened {name}",
                             partial(start_phase, self.folder, phase.phase_id)))
            for item in phase.checkpoints:
                if (phase.phase_id, item.checkpoint_id) not in questions:
                    continue
                asked = one_line(item.checkpoint_id)
                todo.append((f"goals checkpoint record {name} {asked} --status needs_user",
                             f"asked checkpoint {asked} of {name} again",
                             partial(record_checkpoint, self.folder, phase.phase_id,
                                     item.checkpoint_id, status=CheckpointStatus.NEEDS_USER,
                                     summary=item.asked_summary)))  # not a waiver's words
        done, left = [], []
        for command, what, call in todo:
            try:
                with _reading_the_goal():
                    call()
                done.insert(0, what)  # said in the order of the phases
            except _FAILURES as exc:
                left.append(f"`{command}` ({exc})")
        if not todo:
            return "Nothing was closed or accepted since the run's last check"
        said = (f"The run undid what was closed and accepted since its last check: "
                f"{', '.join(done)}" if done else
                "The run could not undo what was closed and accepted since its last check")
        return said + (f". Not undone, so do it by hand: {', '.join(left)}" if left else "")

    def _reply_plan(self, decision: Decision, reply: str) -> _Reply | Decision:
        """How your reply is sent, or the decision that refuses it (nothing is sent)."""
        if decision.kind != "needs_you":
            with _reading_the_goal():
                answered = answered_in(self.goal_dir)
            if decision.kind == "continue" and answered:
                first = answered[0]
                return _refused(
                    f"an answer to {_named_questions(answered, quote=True)} is already "
                    "recorded, and the agent has not closed the question yet, so yours is not "
                    "sent. Go on with --resume: the next step acts on it. If those are not "
                    "your words, put the question to you again (`goals checkpoint record "
                    f"{one_line(first.phase_id)} {one_line(first.checkpoint_id)} --status "
                    "needs_user`: replies recorded before that stop counting), then reply")
            if decision.kind == "continue":
                return _refused("the goal waits on the agent, not on you. Go on with --resume")
            return _refused(decision.reason)
        sessions = {record.session_id for record in self.ledger.records if record.session_id}
        with _reading_the_goal():
            route = reply_route(self.goal_dir, sessions)
        if route.kind == "resume":
            return _Reply(resume=route.session_id, note=None)
        if route.kind == "fresh":
            return _Reply(resume=None, note=REPLY_NOTE)
        where = f"`claude --resume {route.session_id}` in {self.folder}" \
            if route.session_id else f"a session in {self.folder}"
        return _refused(f"{route.why}. Answer in an attended session ({where}, or in the "
                        "project), then go on with --resume")

    def _check_goal(self) -> None:
        """Find the goal again and check its workspace, as before the first step."""
        with _reading_the_goal():
            self._find_again()
            claim_worktree(self.folder)

    def _find_again(self) -> None:
        found = find_goal(self.folder, self.goal_dir.name)
        if found != self.goal_dir:
            raise GoalsError(f"{self.folder} now leads to the goal folder {found}, not to "
                             f"{self.goal_dir}")

    def _settled(self) -> _Settled:
        with _reading_the_goal():
            events = EventStore(self.goal_dir).read_events()
            return _settled_in(events, derive_snapshot(events))

    def _read(self) -> tuple[RunState, list[RecordedReply], _Settled]:
        """The goal's state and the replies its log holds, from one read, and what it had
        settled just before: so nothing got by a reply this read misses counts as settled."""
        if not self.goal_dir.is_dir():
            raise GoalsError(f"the goal's folder {self.goal_dir} is gone: it was moved or "
                             "removed")
        settled = self._settled()
        with _reading_the_goal():
            return (*read_goal(self.goal_dir, since_event=self.ledger.log_start), settled)

    def _start(self, number: int, before: RunState, prompt: str,
               plan: _Reply | None) -> StepRequest:
        """Record the step as started and save it; only then is it handed to the agent."""
        ledger, caps = self.ledger, self.ledger.caps
        usd = _allotment(self.allotment_usd, caps.money_usd, ledger.spent_usd)
        tokens = _allotment(self.allotment_tokens, caps.tokens, ledger.tokens_used)
        env = {RUNNER_STEP_ENV: "1", IN_RUN_ENV: "1", UNATTENDED_ENV: "1"}
        prior_usd = prior_tokens = None
        if plan is not None and plan.resume is not None:
            # Your reply goes to the session that asked, under its own id, without
            # RUNNER_STEP_ENV so the reply hook records it; IN_RUN_ENV stays.
            session_id = plan.resume
            prior_usd, prior_tokens = session_spend(ledger, session_id)
            del env[RUNNER_STEP_ENV]
        else:
            session_id = self.new_session_id()
            if not isinstance(session_id, str) or not session_id:
                raise ValueError(f"the session id source gave {_short(session_id)}; a step "
                                 "needs a non-empty text id")
        note = plan.note if plan is not None else self._answered_note()
        started_at = _check_time(self.clock())
        log_folder = self._step_folder(number)
        log_folder.mkdir(exist_ok=True)  # no parents: a goal folder that is gone stays gone
        started = start_step(ledger, session_id=session_id, phase_id=before.phase_id,
                             started_at=started_at, allotment_usd=usd,
                             allotment_tokens=tokens)
        self._save(started)  # if this fails, the step was never recorded and does not run
        self.ledger = started
        return StepRequest(number=number, prompt=prompt, folder=self.folder,
                           session_id=session_id, allotment_usd=usd, allotment_tokens=tokens,
                           seconds=_step_clock(caps, ledger.active_seconds),
                           log_folder=log_folder, env=env,
                           should_stop=lambda: stop_requested(self.runs),
                           resume_session_id=plan.resume if plan is not None else None,
                           note=note, prior_usd=prior_usd, prior_tokens=prior_tokens)

    def _answered_note(self) -> str | None:
        """For a normal step while a question the person answered is still open: their words,
        and what to do with them, so the session acts on the answer instead of asking again
        or taking it for a yes. None otherwise."""
        with _reading_the_goal():
            answered = answered_in(self.goal_dir)
        if not answered:
            return None
        said = " ".join(
            f"The person has replied to checkpoint {one_line(item.checkpoint_id)} of "
            f"{one_line(item.phase_id)} (reply {one_line(item.reply_id)}): "
            f"\"{_quoted(item.reply_text)}\". If the reply is a yes, close the checkpoint "
            f"citing it: `goals checkpoint record {one_line(item.phase_id)} "
            f"{one_line(item.checkpoint_id)} --status passed --user-message "
            f"{one_line(item.reply_id)}`. If it says no or asks for a change, act on that "
            "instead, and do not close it as passed." for item in answered)
        return f"{said} Then go on to the next step as `/goals:next` says."

    def _clear_waiting(self) -> None:
        """Before the first step this start runs: an old `waiting.md` no longer holds."""
        if self.went_on:
            return
        self._check_lock()
        (self.runs / self.run_id / WAITING_NAME).unlink(missing_ok=True)
        self.went_on = True

    def _settle_waiting(self) -> tuple[Path | None, str]:
        """At the end, once the ledger is saved: `waiting.md` written when the goal waits on
        you, removed when it does not, left alone when the run never read the goal. The path
        written, and what to add to the run's reason."""
        path = self.runs / self.run_id / WAITING_NAME
        try:
            self._check_lock()
            if self.waits_on_you is False:
                path.unlink(missing_ok=True)
            elif self.waits_on_you and self.waiting is not None:
                with _reading_the_goal():
                    text = self.waiting(self.goal_dir, self.ledger)
                if not isinstance(text, str):
                    raise GoalsError(f"it gave {_short(text)}, not text")
                _write_private(path, text)
                return path, ""
        except (*_FAILURES, _LockLost) as exc:
            return None, f"; {WAITING_NAME} was not written: {exc}"
        return None, ""

    def _check_lock(self) -> None:
        """Raise _LockLost unless the goal's lock still holds this run's record."""
        try:
            held = read_lock(self.runs)
        except LockError as exc:
            raise _LockLost(f"the goal's lock was taken or damaged ({exc}); another run may "
                            "own the ledger now, so this run wrote nothing more") from exc
        if held != self.mine:
            what = "removed" if held is None else f"taken by pid {held.pid} on {held.host}"
            raise _LockLost(f"the goal's lock was {what} while this run held it; another run "
                            "may own the ledger now, so this run wrote nothing more")

    def _save(self, ledger: Ledger) -> None:
        # save_ledger makes missing folders; a goal folder that was moved must not be made again.
        if not self.goal_dir.is_dir():
            raise GoalsError(f"the goal's folder {self.goal_dir} is gone: it was moved or "
                             "removed")
        self._check_lock()  # never write a ledger another run may own
        save_ledger(ledger, self.path)

    def _end(self, decision: Decision) -> RunResult:
        """Save why the run ended; then, only if that worked, remove a stop file it ended on."""
        decision = _with_notes(decision, self.notes)  # what cleanup said, with no step to keep it
        reason = decision.reason
        self.ledger = replace(self.ledger, stop_reason=decision.reason)
        try:
            self._save(self.ledger)
            saved = True
        except (*_FAILURES, _LockLost) as exc:
            saved = False
            reason += f"; the ledger was not saved: {exc}"
        waiting_path = None
        if saved:
            waiting_path, said = self._settle_waiting()
            reason += said
        if self.ended_on_stop_file and not saved:
            reason += ("; the stop file was left in place, since the ledger saying why the run "
                       "stopped was not saved")
        elif self.ended_on_stop_file:
            try:
                clear_stop(self.runs)
            except OSError as exc:
                reason += (f"; the stop file could not be removed, so the next start would "
                           f"stop at once: remove it by hand ({exc})")
        return RunResult(replace(decision, reason=reason), self.ledger, self.path, waiting_path)


@dataclass(frozen=True)
class _Reply:
    """How your reply is sent: resumed in the session that asked, or in a new session with
    a note."""

    resume: str | None
    note: str | None


@dataclass(frozen=True)
class _Settled:
    """What a goal's log holds as settled, to tell later what was settled since."""

    #: (phase id, checkpoint id) of each question to the person that is closed, or open with
    #: a reply that answers it -> whether it is closed, and the reply. A question closed
    #: again on another reply so differs from before.
    questions: dict[tuple[str, str], tuple[bool, str]]
    #: Each accepted phase -> how often the log accepts it, so one accepted again differs.
    accepted: dict[str, int]
    #: Whether the goal is held to the research rules (`held_to_research`): one called
    #: build since rests on a yes the undo withdraws.
    research: bool = False


def _settled_in(events: list[Event], snapshot: GoalSnapshot) -> _Settled:
    questions = {(item.phase_id, item.checkpoint_id): (False, item.reply_id)
                 for item in answered_questions(snapshot)}
    questions |= {(phase.phase_id, item.checkpoint_id): (True, item.user_message_id)
                  for phase in snapshot.phases for item in phase.checkpoints
                  if is_user_checkpoint(item) and item.status in COMPLETE_CHECKPOINT_STATUSES}
    accepts = [event.payload.get("phase_id") for event in events
               if event.event_type == EventType.PHASE_ACCEPTED]
    return _Settled(questions, {phase.phase_id: accepts.count(phase.phase_id)
                                for phase in snapshot.phases
                                if phase.status == PhaseStatus.ACCEPTED},
                    held_to_research(snapshot))


def _record_kind(folder: Path, kind: str) -> None:
    """What `goals assess kind <kind>` records."""
    goal_id = load_active_snapshot(folder).goal_id
    append_event(folder, Event(goal_id=goal_id, event_type=EventType.GOAL_KIND_RECORDED,
                               payload={"kind": kind}))


def _changed(before: dict, now: dict) -> set:
    """What `now` holds that `before` does not, or holds otherwise."""
    return {key for key, value in now.items() if before.get(key) != value}


def _unexpected_replies(before: list[RecordedReply], after: list[RecordedReply],
                        request: StepRequest | None) -> str | None:
    """What is wrong with the replies added since `before`, or None (see `_Run._tripwire`).
    `request` is the step that ran in between, or None between steps."""
    if after[:len(before)] != before:
        return "the replies recorded before it changed"
    new = after[len(before):]
    if request is None:
        return f"{_replies_counted(len(new))} since the last step" if new else None
    if request.resume_session_id is None:
        return f"{_replies_counted(len(new))} in a step that delivered none" if new else None
    if not new:
        return None
    if len(new) > 1:
        return f"{_replies_counted(len(new))} where the run delivered one"
    (reply,) = new
    if reply.session_id != request.resume_session_id:
        return "it came from another session than the one the run resumed"
    if not _same_words(reply.text, request.prompt):
        return "it holds other words than the ones the run sent"
    return None


def _same_words(recorded: str, sent: str) -> bool:
    """Exactly what the reply hook records for the words sent (`reply_as_recorded`, the
    hook's own code): them whole, or for a reply longer than it keeps, its shortened form."""
    return recorded == reply_as_recorded(sent)


def _replies_counted(number: int) -> str:
    return f"{number} {'reply' if number == 1 else 'replies'}"


def _quoted(text: str) -> str:
    """The person's words for a note: one line, no backticks or control characters, at most
    `REPLY_QUOTE_CHARS`."""
    flat = one_line(text)
    return flat if len(flat) <= REPLY_QUOTE_CHARS else flat[:REPLY_QUOTE_CHARS - 1] + "…"


def _named_questions(answered: list[AnsweredQuestion], *, quote: bool = False) -> str:
    return ", ".join(f"checkpoint {one_line(item.checkpoint_id)} of {one_line(item.phase_id)} "
                     f"(reply {one_line(item.reply_id)}"
                     + (f': "{_quoted(item.reply_text)}"' if quote else "") + ")"
                     for item in answered)


def _write_private(path: Path, text: str) -> None:
    """Write `text` to `path` through a temp file and a rename, private to its owner (0600),
    so a reader never sees half of it. A symlink at `path` is replaced, never followed."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def check_reply(text: object) -> str:
    """Your reply as it is sent (without the blank space around it), or ValueError saying
    why it is not sent: it is empty; it starts with "/", which Claude Code reads as a
    command and the reply hook does not record; it starts with "-", which `claude` could
    read as an option (the prompt follows `-p`, and its help names no `--` to end the
    options); it reads like a notice the host sends on its own, which the hook does not
    record either; or it holds a NUL character, which no program argument can. The
    command checks it too, before anything is made."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("the reply is empty")
    words = text.strip()
    if words.startswith("/"):
        raise ValueError("a reply that starts with '/' is read as a command, and the reply "
                         "hook does not record it as your answer; start it another way")
    if words.startswith("-"):
        raise ValueError("a reply that starts with '-' could be read by claude as an option; "
                         "start it another way")
    if is_automatic_notice(words):
        raise ValueError("the reply starts like a notice Claude Code sends on its own, which the "
                         "reply hook does not record as your answer; start it another way")
    if "\x00" in words:
        raise ValueError("the reply holds a NUL character, which cannot be passed to claude")
    return words


@contextmanager
def _reading_the_goal() -> Iterator[None]:
    """Around every read of the goal: an error of a kind the run does not expect becomes a
    GoalsError, so a log of a shape the engine cannot replay (it raises KeyError, say) ends
    the run with a reason, not a traceback. The only broad catch in the loop."""
    try:
        yield
    except subprocess.CalledProcessError as exc:  # its own text differs between Pythons
        command = (" ".join(str(part) for part in exc.cmd)
                   if isinstance(exc.cmd, (list, tuple)) else str(exc.cmd))
        said = exc.stderr.strip() if isinstance(exc.stderr, str) else ""
        raise GoalsError(f"a command it ran failed with exit code {exc.returncode}: {command}"
                         + (f" ({said})" if said else "")) from exc
    except UnicodeDecodeError as exc:
        raise GoalsError("the goal's log could not be read: a file it reads is not UTF-8 "
                         "text") from exc
    except _FAILURES:
        raise
    except RecursionError as exc:  # Python's own words for it differ between versions
        raise GoalsError("the goal's log could not be read: it is nested too deeply to "
                         "read") from exc
    except Exception as exc:  # noqa: BLE001 - see above
        raise GoalsError(f"the goal's log could not be read: {type(exc).__name__}: {exc}") from exc


def _ledger_problem(exc: BaseException) -> str:
    """Why a saved ledger cannot be used, in the loop's own words where Python's own differ
    between versions; the ledger module's own reasons and the system's are kept."""
    if isinstance(exc, RecursionError):
        return "it is nested too deeply to read"
    if isinstance(exc, json.JSONDecodeError):
        return f"it is not valid JSON (line {exc.lineno}, column {exc.colno})"
    if isinstance(exc, UnicodeDecodeError):
        return "it is not UTF-8 text"
    return str(exc)


def _outcome_problem(outcome: object) -> str | None:
    """What is wrong with what the agent returned, or None. Checked before anything uses it:
    a value that is not text or a usable number could not be saved, or could not even be
    compared with a cap (a whole number too big for a float raises OverflowError)."""
    if not isinstance(outcome, StepOutcome):
        return f"it returned {_short(outcome)}, not a StepOutcome"
    if not isinstance(outcome.state, str):
        return f"its outcome's state {_short(outcome.state)} is not text"
    for name in ("session_id", "detail"):
        value = getattr(outcome, name)
        if value is not None and not isinstance(value, str):
            return f"its outcome's {name} {_short(value)} is not text"
    for name in ("tokens", "left_running"):
        value = getattr(outcome, name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or not _fits_a_float(value)):
            return f"its outcome's {name} {_short(value)} is not a whole number of a usable size"
    for name in ("cost_usd", "seconds"):
        value = getattr(outcome, name)
        if isinstance(value, int) and not _fits_a_float(value):
            return f"its outcome's {name} {_short(value)} is too big for any number"
    return None


def _fits_a_float(value: int) -> bool:
    try:
        float(value)
    except OverflowError:
        return False
    return True


def _short(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 40 else text[:37] + "..."


def _check_time(value: object) -> str:
    """A time from the clock: the lock and the ledger keep it as text."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"the clock gave {_short(value)}; a run needs the time as text")
    return value


def _allotment(given: float | None, cap: float | None, used: float) -> float | None:
    """A step's allotment of one kind: what the cap leaves, or the share given, cut to it."""
    if cap is None:
        return given
    left = max(cap - used, 0)
    return left if given is None else min(given, left)


def _step_clock(caps: Caps, active_seconds: float) -> float | None:
    if caps.step_minutes is None:
        return None
    seconds = caps.step_minutes * 60.0
    if caps.active_hours is not None:
        seconds = min(seconds, max(caps.active_hours * 3600.0 - active_seconds, 0.0))
    return seconds


def check_run_id(run_id: object) -> None:
    """ValueError unless `run_id` can name a run's folder. The command checks it too, before
    it creates a goal."""
    if (not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)
            or run_id.lower() in _TAKEN):
        raise ValueError(f"a run id is 1 to 64 letters, digits, dots, dashes or underscores, "
                         f"starts with a letter or digit, and is not {STOP_NAME} or "
                         f"{LOCK_NAME}; got {run_id!r}")


def _check_allotment(kind: str, value: object, *, whole: bool) -> None:
    if value is None:
        return
    number = (not isinstance(value, bool)
              and isinstance(value, int if whole else (int, float))
              and math.isfinite(value) and value > 0)
    if not number:
        raise ValueError(f"a step's {kind} allotment, when given, must be a "
                         f"{'whole ' if whole else ''}number above zero; got {value!r}")


def _error(reason: str) -> Decision:
    return Decision("agent_error", reason, EXIT_AGENT_ERROR)


def _refused(why: str) -> Decision:
    return Decision("refused", f"your reply was not sent: {why}", EXIT_REFUSED)


def _not_started(exc: Exception) -> Decision:
    return _error(f"the run did not start: {exc}")


def _with_notes(decision: Decision, notes: list[str]) -> Decision:
    """The decision with what cleanup and recover said added to its reason, when any."""
    if not notes:
        return decision
    return replace(decision, reason=f"{decision.reason}; before the first step: "
                                    f"{'; '.join(notes)}")
