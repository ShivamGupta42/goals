"""The Claude Code agent of an unattended run: each loop step is one headless session.

    agent = claude_agent(model=..., allowed_tools=[...], denied_tools=[...], base_env={...},
                         plugin_dir=..., add_dir=..., claude_bin=..., poll_seconds=...)
    result = run_loop(folder, agent, ..., cleanup=stop_leftover_sessions)

`goals run --unattended` (`goals.run_command`) builds it. Every choice of
policy is an input with no default: the model (None: the tool picks), the tools allowed
and denied, the environment a session starts from, the plugin folder and the extra
folder, the `claude` program, and how often a stop request is looked for. This module
never reads `os.environ`; the command that builds the agent decides all of them.

One step, from the loop's `StepRequest`:

1. Refuse to start a session that would have no budget, no clock or an id the tool
   does not take: no money allotment, or one under one cent once rounded down to whole
   cents (`--max-budget-usd` takes two decimals, and is never rounded up past the
   allotment); no step clock (the run's caps set no `step_minutes`); a session id that is
   not a UUID in its usual form (`--session-id` takes only a UUID). The step then ends
   as `did_not_start`, cost 0.0, tokens 0, and says why.
2. Start the session (`runner.claude.run_session`): the step's prompt, its folder as
   the working folder, the session id the loop chose, the budget, the step's clock,
   `StepRequest.env` laid over `base_env`, the step's note (`--append-system-prompt`)
   when it has one, and `session.jsonl` (the record) and `session.pid` (see
   `stop_leftover_session`) in the step's log folder. The loop's stop check is asked
   every `poll_seconds`; a yes stops the session (SIGINT first).
3. Turn how it ended into a `StepOutcome` (`step_outcome`).

A step that delivers your reply to the session that asked (`resume_session_id`) resumes
it with `--resume` and no `--session-id` (whether the two combine is unproven), and
without `GOALS_RUNNER_STEP` in its environment, even when `base_env` has it, so the reply
hook records the reply as your words. Its id must be a UUID: `--resume` also takes a
name or a search term. Its session reports running totals since it began, so it is
charged only what they grew by (`resumed_outcome`).

The step's token allotment is not passed on: the tool has no flag for one. Instead, each
time the stop check is asked, the tokens in the session's record so far are counted
(`runner.claude.tokens_so_far`), and the session is stopped once they reach the
allotment: the step is `tokens_hit`. The record is this run's own, so a resumed session
is judged on this run's tokens. The step's charge is still settled after it ends.
"""

from __future__ import annotations

import math
import os
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path

from goals.run_loop import LEDGER_NAME, RUNNER_STEP_ENV, Agent, StepRequest
from goals.run_state import step_state
from goals.runner import claude
from goals.runner.decide import StepOutcome
from goals.runner.ledger import StepRecord, load_ledger

#: The plugin's name, as `.claude-plugin/plugin.json` gives it and a session's start
#: record lists it.
GOALS_PLUGIN = "goals"
#: The hook event whose run shows the goals plugin's hooks are in place.
START_HOOK = "SessionStart"
#: The outcome a hook's response record gives when the hook ran without trouble.
HOOK_SUCCEEDED = "success"
SESSION_LOG = "session.jsonl"
PID_FILE = "session.pid"


def claude_agent(
    *,
    model: str | None,
    allowed_tools: Sequence[str],
    denied_tools: Sequence[str],
    base_env: Mapping[str, str],
    plugin_dir: Path,
    add_dir: Path,
    claude_bin: str,
    poll_seconds: float,
) -> Agent:
    """The agent the loop calls for each step: one headless Claude Code session.

    Raises ValueError at once for an input it cannot use: a model that is not None or
    text, a tool list that is one string or holds anything but tool names (empty, or
    starting with "-", which the tool would read as a flag; the allowed list may not be
    empty), an environment that is not text to text, an empty `claude_bin`, or a
    `poll_seconds` that is not a number above zero.

    The plugin folder, the extra folder and a `claude_bin` that names a folder are made
    absolute here, from the folder this process is in now; a bare program name is left
    for the session's PATH to find.
    """
    if model is not None and (not isinstance(model, str) or not model):
        raise ValueError(f"model must be None or a model name; got {model!r}")
    allowed = _tool_names("allowed_tools", allowed_tools)
    if not allowed:
        raise ValueError("allowed_tools must name at least one tool")
    denied = _tool_names("denied_tools", denied_tools)
    if not isinstance(base_env, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in base_env.items()):
        raise ValueError("base_env must map names to values, all of them text")
    if not isinstance(claude_bin, str) or not claude_bin:
        raise ValueError(f"claude_bin must name the claude program; got {claude_bin!r}")
    if (isinstance(poll_seconds, bool) or not isinstance(poll_seconds, (int, float))
            or not math.isfinite(poll_seconds) or poll_seconds <= 0):
        raise ValueError(f"poll_seconds must be a number above zero; got {poll_seconds!r}")
    env = dict(base_env)
    plugin, extra = Path(os.path.abspath(plugin_dir)), Path(os.path.abspath(add_dir))
    if os.sep in claude_bin or (os.altsep and os.altsep in claude_bin):
        claude_bin = os.path.abspath(claude_bin)

    def run_step(request: StepRequest) -> StepOutcome:
        refusal = _refusal(request) or _no_start_times()
        if refusal:
            return StepOutcome(state="did_not_start", cost_usd=0.0, tokens=0, seconds=0.0,
                               session_id=None, detail=refusal)
        resume = request.resume_session_id
        session_env = {**env, **request.env}
        if resume is not None:  # the reply hook must record the reply as the person's words
            session_env.pop(RUNNER_STEP_ENV, None)
        should_stop, over = request.should_stop, []
        if request.allotment_tokens is not None:
            should_stop = _stop_at_allotment(request, over)
        session = claude.SessionRequest(
            prompt=request.prompt, cwd=request.folder, model=model, plugin_dir=plugin,
            add_dir=extra, allowed_tools=allowed, budget_usd=float(_whole_cents(
                request.allotment_usd)), timeout_seconds=request.seconds,
            log_path=request.log_folder / SESSION_LOG, env=session_env,
            claude_bin=claude_bin, session_id=None if resume else request.session_id,
            resume_id=resume, note=request.note, disallowed_tools=denied,
            should_stop=should_stop, poll_seconds=poll_seconds,
            pid_path=request.log_folder / PID_FILE)
        try:
            ended = claude.run_session(session)
        except OSError as exc:
            ended = _could_not_run(session, exc)
        outcome = step_outcome(ended, plugin, over[0] if over else None)
        return outcome if resume is None else resumed_outcome(outcome, ended, request)

    return run_step


def _stop_at_allotment(request: StepRequest, over: list[str]) -> Callable[[], bool]:
    """The step's stop check: your stop first, then the step's token allotment. When the
    allotment is what stops it, the reason is added to `over`."""
    log, allotment = request.log_folder / SESSION_LOG, request.allotment_tokens

    def should_stop() -> bool:
        if request.should_stop():
            return True
        used = claude.tokens_so_far(log)
        if used < max(allotment, 1):  # nothing counted never stops a session
            return False
        over.append(f"stopped at its token allotment: the session had used {used} tokens, "
                    f"and the step's allotment was {allotment}")
        return True

    return should_stop


def stop_leftover_session(log_folder: Path, session_id: str) -> str | None:
    """Stop the session a step's pid file names, if a run that died left it running.

    For `run_loop(recover=lambda step, folder: stop_leftover_session(folder,
    step.session_id))`; `stop_leftover_sessions` does the same for every run of the goal.
    None when the step left no pid file. The step's folder and the run's folder above
    it must not be symlinks, and the pid file must pass `_check_pid_file`; then
    `runner.claude.stop_leftover` decides, with `session_id` as the session expected
    there. ValueError for a file or record that is refused, RuntimeError when the
    session may still run but cannot be checked or stopped; nothing is signalled then.
    """
    folder = Path(log_folder)
    for path in (folder.parent, folder):
        if os.path.islink(path):
            raise ValueError(f"{path} is a symlink, so a pid file under it is not trusted; "
                             "nothing was signalled. Check by hand, then remove it")
    pid_file = folder / PID_FILE
    if not _check_pid_file(pid_file):
        return None
    return claude.stop_leftover(pid_file, session_id)


def stop_leftover_sessions(runs_folder: Path) -> str | None:
    """Stop the sessions runs of a goal that died left running, for `run_loop(cleanup=...)`.

    The loop calls it with the goal's `runs/` folder before any ledger is read, so a
    session left by a run that died is stopped whatever run id starts next. A pid file
    sits where a session could edit it, so it is trusted only where a run's ledger shows
    a step started and never closed, and only for that step's session id:

    - Each run folder (not a symlink) with a ledger that loads: its open step's
      `session.pid`, if there is one, is checked as in `stop_leftover_session`. When it
      fails a check, or `runner.claude.stop_leftover` refuses it, the start is refused
      after the others are dealt with (RuntimeError naming them all): the session it
      should name may still be running, and a person must look.
    - Anything else is skipped and named in the returned note, never acted on: a run
      folder that is a symlink, a ledger that is missing, a symlink or cannot be loaded,
      and a pid file in a step the ledger does not show open.

    These checks are defence in depth, not a sandbox: the command must deny the session
    any write under `runs/`. None when there is nothing to say.
    """
    runs = Path(runs_folder)
    if os.path.islink(runs):
        raise RuntimeError(f"{runs} is a symlink, so nothing under it is trusted; check it by "
                           "hand")
    try:
        entries = sorted(runs.iterdir())
    except FileNotFoundError:
        return None
    said, refused = [], []
    for run_dir in entries:
        if os.path.islink(run_dir):
            said.append(f"{run_dir.name}: skipped, its folder is a symlink")
            continue
        if not run_dir.is_dir():
            continue  # the lock, the stop file
        pid_files = sorted(run_dir.glob(f"step-*/{PID_FILE}"))
        step, problem = _open_step(run_dir)
        if problem:
            ignored = f" ({len(pid_files)} pid files ignored)" if pid_files else ""
            if pid_files or "no ledger" not in problem:
                said.append(f"{run_dir.name}: skipped, {problem}{ignored}")
            continue
        expected = run_dir / f"step-{step.number:04d}" / PID_FILE if step else None
        for pid_file in pid_files:
            if pid_file != expected:
                said.append(f"{run_dir.name} {pid_file.parent.name}: pid file ignored, the "
                            "ledger shows no step open there")
        if expected is None:
            continue
        where = f"{run_dir.name} {expected.parent.name}"
        try:
            note = stop_leftover_session(expected.parent, step.session_id)
        except (ValueError, RuntimeError, OSError) as exc:
            refused.append(f"{where}: {exc}")
            continue
        if note:
            said.append(f"{where}: {note}")
    if refused:
        done = f" (also: {'; '.join(said)})" if said else ""
        raise RuntimeError(f"a session an earlier run left may still run, and needs a person: "
                           f"{'; '.join(refused)}{done}")
    return "; ".join(said) or None


def _open_step(run_dir: Path) -> tuple[StepRecord | None, str | None]:
    """The step the run's ledger shows started and never closed (or None), or why the ledger
    cannot be used. A ledger is never guessed at."""
    ledger_path = run_dir / LEDGER_NAME
    if os.path.islink(ledger_path):
        return None, "its ledger is a symlink"
    if not ledger_path.exists():
        return None, "no ledger"
    try:
        ledger = load_ledger(ledger_path)
    except (ValueError, OSError, RecursionError) as exc:
        return None, f"its ledger cannot be loaded ({type(exc).__name__})"
    return ledger.open_step(), None


def _check_pid_file(pid_file: Path) -> bool:
    """False when there is no pid file. ValueError unless it is a regular file, not a
    symlink, owned by this user, and writable by no one else."""
    try:
        info = os.lstat(pid_file)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        why = "it is a symlink"
    elif not stat.S_ISREG(info.st_mode):
        why = "it is not a regular file"
    elif info.st_uid != os.getuid():
        why = "it is owned by another user"
    elif info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        why = "others may write to it"
    else:
        return True
    raise ValueError(f"{pid_file} is not trusted ({why}); nothing was signalled. Check by hand "
                     "whether a session from that step still runs, then remove it")


def step_outcome(ended: claude.SessionResult, plugin_dir: Path,
                 over_allotment: str | None = None) -> StepOutcome:
    """The step's outcome from how its session ended. The first rule that matches wins:

    1. Stopped, and not at the token allotment (`over_allotment` is None): `stopped`,
       at your request.
    2. Never started (no `system/init` record, the clock ran out first included):
       `did_not_start`.
    3. A start record does not list the goals plugin from `plugin_dir` (or lists no
       plugins): `plugin_missing`. Every start record is checked: a later turn starts
       with one of its own.
    4. No `SessionStart` hook response, or one whose outcome is not a success:
       `hooks_missing`. The records do not say which plugin a hook came from, so every
       start hook must have succeeded.
    5. Stopped at the token allotment: `tokens_hit`, with `over_allotment` as the detail.
    6. Otherwise the session starter's state, by `run_state.step_state`.

    Cost and tokens are None (unknown, so the loop charges the step's whole allotment)
    unless the record settles them:

    - A session cut off by its clock or by a stop, or ended by a signal from outside (a
      negative exit code): always unknown. A result record may be its last line, but the
      process ran on after it until it was stopped.
    - A session that never started: 0.0 and 0 when the log holds no record of a session
      at all (no `system`, `assistant`, `user` or `result` record: the program failed
      before it began); the last result record's figures when that record ends the log;
      otherwise unknown.
    - Any other: the last result record's figures when that record ends the log;
      otherwise unknown (it ended without one, or a later turn began after it).

    Tokens are the larger of two sums in that record: the counters of `usage`, and the
    same counters of every model in `modelUsage` (see `runner.claude.USAGE_COUNTERS`).
    The second also counts helper agents and matches the cost; the first can be lower,
    never higher, so the larger never undercounts.
    """
    end = ended.ending
    session_id = ended.session_id if isinstance(ended.session_id, str) and ended.session_id \
        else None
    if ended.state in ("timed_out", "stopped") or _killed(ended.exit_code):
        cost, tokens = None, None
    elif not end.get("started") and not end.get("session_records"):
        cost, tokens = 0.0, 0
    elif end.get("result_last"):
        cost, tokens = ended.cost_usd, _tokens(end)
    else:
        cost, tokens = None, None
    if ended.state == "stopped" and over_allotment is None:
        state, detail = "stopped", ended.detail
    elif not end.get("started"):
        state = "did_not_start"
        detail = ended.detail if ended.state == "didnt_start" \
            else f"no init record ({ended.detail})"
    elif problem := _plugin_problem(end, plugin_dir):
        state, detail = "plugin_missing", problem
    elif problem := _hooks_problem(end):
        state, detail = "hooks_missing", problem
    elif over_allotment is not None:
        state, detail = "tokens_hit", over_allotment
    else:
        state, detail = step_state(ended.state), ended.detail
    return StepOutcome(state=state, cost_usd=cost, tokens=tokens, seconds=ended.seconds,
                       session_id=session_id, detail=detail or ended.state,
                       left_running=ended.left_running)


def resumed_outcome(outcome: StepOutcome, ended: claude.SessionResult,
                    request: StepRequest) -> StepOutcome:
    """The outcome of a step that resumed a session, charged only what the session grew by.

    A resumed session's result record gives totals since it began: `total_cost_usd` and
    `modelUsage` include its earlier runs (`usage` covers only this turn, so it is not
    used here, but to check them). The step's figures are those totals less what the ledger
    charged the session before (`request.prior_usd`, `request.prior_tokens`). A kind is
    unknown (None, so the loop charges the step's whole allotment of it) when its earlier
    figure is unknown or the new total is lower than the earlier one. Both are unknown
    when the session reports an id other than the one resumed (its totals cannot be tied
    to the earlier ones), and when the totals cannot be shown to cover the conversation:
    the token totals' growth is unknown, `usage` is missing, or this run's `usage` is more
    than the totals grew by (totals that covered only this run would be charged too little). A figure `step_outcome` already
    left unknown stays so, and a step that never began still costs nothing.
    """
    if not ended.ending.get("result_last"):
        return outcome  # unknown, or nothing began: not a total
    if outcome.session_id is not None and outcome.session_id != request.resume_session_id:
        return replace(outcome, cost_usd=None, tokens=None, detail=(
            f"{outcome.detail}; the session reported id {outcome.session_id}, not "
            f"{request.resume_session_id}, the one resumed, so its totals cannot be tied to "
            "the earlier ones and the step is charged its whole allotment"))
    grown = _growth(ended.ending.get("model_usage_tokens"), request.prior_tokens)
    this_run = ended.ending.get("usage_tokens")
    # The premise, checked where it can be: the per-model totals cover the whole
    # conversation, so they grew by at least what this run used. Totals that cover only
    # this run would grow by less, and charging the growth would charge too little.
    covers_all = grown is not None and this_run is not None and this_run <= grown
    cost = outcome.cost_usd
    if cost is not None:
        cost = _growth(cost, request.prior_usd) if covers_all else None
    tokens = grown if outcome.tokens is not None and covers_all else None
    return replace(outcome, cost_usd=cost, tokens=tokens)


def _growth(total: float | None, prior: float | None) -> float | None:
    if total is None or prior is None or total < prior:
        return None
    return total - prior


def _tool_names(name: str, tools: object) -> tuple[str, ...]:
    if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence) or not all(
            isinstance(tool, str) and tool and not tool.startswith("-") for tool in tools):
        raise ValueError(f"{name} must be a list of tool names, each non-empty text that does "
                         f"not start with '-' (the tool would read that as a flag); got {tools!r}")
    return tuple(tools)


def _whole_cents(usd: object) -> Decimal | None:
    """`usd` rounded down to whole cents, or None for anything that is not a finite amount
    of at least zero, or is too large to hold in cents (1e27 and up). Through its decimal
    text, so 0.29 stays 0.29 (0.29 * 100 is just under 29 as a float)."""
    if (isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd)
            or usd < 0):
        return None
    try:
        return Decimal(repr(usd)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    except InvalidOperation:  # more digits than the default precision holds
        return None


def _refusal(request: StepRequest) -> str | None:
    """Why the step must not start a session, or None."""
    if request.allotment_usd is None:
        return ("not started: the step has no money allotment, and a session must not run "
                "without a budget; give the run a money cap")
    cents = _whole_cents(request.allotment_usd)
    if cents is None:
        return (f"not started: the step's money allotment {request.allotment_usd!r} is not a "
                "usable amount for --max-budget-usd")
    if cents <= 0:
        return (f"not started: the step's money allotment {request.allotment_usd!r} is under "
                "one cent, the least --max-budget-usd takes in whole cents")
    seconds = request.seconds
    if seconds is None:
        return ("not started: the step has no clock (the run's caps set no step_minutes), "
                "and a session must not run without one")
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds <= 0):
        return f"not started: the step's clock {seconds!r} is not a number of seconds above zero"
    if not _is_uuid(request.session_id):
        return (f"not started: the session id {request.session_id!r} is not a UUID, the only "
                "kind --session-id takes")
    resume = request.resume_session_id
    if resume is not None and (not _is_uuid(resume) or resume != request.session_id):
        return (f"not started: the session to resume, {resume!r}, must be a UUID and the "
                "step's own session id (--resume also takes a name or a search term, so "
                "nothing else is sent)")
    return None


def _no_start_times() -> str | None:
    """Why no session may start when `ps` cannot give a process's start time: its pid file
    could never tell it apart from a later process, so a session left running by a crash
    could not be stopped, and every later start would refuse it."""
    if claude.process_start(os.getpid()) is not None:
        return None
    return ("not started: the start time of a process cannot be read (no usable ps), so a "
            "session left running could not be told apart from another process later")


def _is_uuid(text: object) -> bool:
    if not isinstance(text, str):
        return False
    try:
        return str(uuid.UUID(text)) == text.lower()
    except ValueError:
        return False


def _could_not_run(session: claude.SessionRequest, exc: OSError) -> claude.SessionResult:
    """How a session that `run_session` could not run ended, from whatever record it left:
    the program would not start, the log could not be opened, the pid file could not be
    written (the session was stopped first), or it could not be removed. It may have been
    cut off, so its figures count as unknown even when a result record ends its log;
    only a log with no record of a session costs nothing."""
    end = {**claude.session_ending(claude.read_jsonl(session.log_path)), "result_last": False}
    return claude.SessionResult(
        state="error" if end["started"] else "didnt_start", session_id=end["session_id"],
        cost_usd=end["cost_usd"], models_used=end["models_used"],
        detail=f"the session could not be run ({type(exc).__name__}: {exc.strerror or exc})",
        ending=end)


def _killed(exit_code: object) -> bool:
    """Whether a signal ended the process (a negative exit code from subprocess)."""
    return isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code < 0


def _tokens(end: dict) -> int | None:
    found = [count for count in (end.get("usage_tokens"), end.get("model_usage_tokens"))
             if count is not None]
    return max(found) if found else None


def _plugin_problem(end: dict, plugin_dir: Path) -> str | None:
    """Why the session's start records do not show the goals plugin from `plugin_dir`."""
    wanted = os.path.realpath(plugin_dir)
    for listed in end.get("plugins") or [None]:
        if listed is None:
            return (f"the session's start record lists no plugins, so the {GOALS_PLUGIN} plugin "
                    f"from {plugin_dir} cannot be seen loaded")
        named = [entry for entry in listed if entry.get("name") == GOALS_PLUGIN]
        if not any(isinstance(entry.get("path"), str)
                   and os.path.realpath(entry["path"]) == wanted for entry in named):
            if named:
                return (f"the {GOALS_PLUGIN} plugin the session loaded is from "
                        f"{named[0].get('path')}, not from {plugin_dir}")
            return (f"the {GOALS_PLUGIN} plugin from {plugin_dir} is not among the plugins the "
                    "session loaded")
    return None


def _hooks_problem(end: dict) -> str | None:
    """Why the session's record does not show its start hooks ran without trouble."""
    outcomes = (end.get("hooks") or {}).get(START_HOOK) or []
    if not outcomes:
        return (f"the session's record holds no {START_HOOK} hook response, so the "
                f"{GOALS_PLUGIN} plugin's hooks cannot be seen to have run")
    if any(outcome != HOOK_SUCCEEDED for outcome in outcomes):
        return (f"a {START_HOOK} hook did not succeed (outcomes: "
                f"{', '.join(str(outcome) for outcome in outcomes)})")
    return None
