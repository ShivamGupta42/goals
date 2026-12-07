"""The Claude Code agent of an unattended run: each loop step is one headless session.

    agent = claude_agent(model=..., allowed_tools=[...], denied_tools=[...], base_env={...},
                         plugin_dir=..., add_dir=..., claude_bin=..., poll_seconds=...)
    result = run_loop(folder, agent, ..., cleanup=stop_leftover_sessions)

Nothing in `goals` calls it yet, and no command-line option builds it. Every choice of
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
   `StepRequest.env` laid over `base_env`, and `session.jsonl` (the record) and
   `session.pid` (see `stop_leftover_session`) in the step's log folder. The loop's
   stop check is asked every `poll_seconds`; a yes stops the session (SIGINT first).
3. Turn how it ended into a `StepOutcome` (`step_outcome`).

The step's token allotment is not passed on: the tool has no flag for one. Tokens are
counted from what the session reports, after it ends.
"""

from __future__ import annotations

import math
import os
import uuid
from collections.abc import Mapping, Sequence
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path

from goals.run_loop import Agent, StepRequest
from goals.run_state import step_state
from goals.runner import claude
from goals.runner.decide import StepOutcome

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
        refusal = _refusal(request)
        if refusal:
            return StepOutcome(state="did_not_start", cost_usd=0.0, tokens=0, seconds=0.0,
                               session_id=None, detail=refusal)
        session = claude.SessionRequest(
            prompt=request.prompt, cwd=request.folder, model=model, plugin_dir=plugin,
            add_dir=extra, allowed_tools=allowed, budget_usd=float(_whole_cents(
                request.allotment_usd)), timeout_seconds=request.seconds,
            log_path=request.log_folder / SESSION_LOG, env={**env, **request.env},
            claude_bin=claude_bin, session_id=request.session_id, disallowed_tools=denied,
            should_stop=request.should_stop, poll_seconds=poll_seconds,
            pid_path=request.log_folder / PID_FILE)
        try:
            ended = claude.run_session(session)
        except OSError as exc:
            ended = _could_not_run(session, exc)
        return step_outcome(ended, plugin)

    return run_step


def stop_leftover_session(log_folder: Path) -> str | None:
    """Stop the session a step's pid file names, if a run that died left it running.

    For `run_loop(recover=...)`. None when the step left no pid file (its session had
    ended, or never started). Otherwise a sentence saying what was found and done. Only
    a process whose pid is alive, still leads the session's process group and started
    at the time recorded is stopped (SIGTERM, then SIGKILL, to its whole group). Raises
    ValueError for a pid file that is not one, and RuntimeError when the session may
    still run but cannot be checked or stopped; see `runner.claude.stop_leftover`.
    """
    return claude.stop_leftover(Path(log_folder) / PID_FILE)


def stop_leftover_sessions(runs_folder: Path) -> str | None:
    """Stop every session that any run of a goal left running, from all its pid files.

    For `run_loop(cleanup=...)`, which calls it with the goal's `runs/` folder before
    any ledger is read, so a session left by a run that died is stopped whatever run id
    starts next. Every `<run>/step-*/session.pid` under it is handed to
    `stop_leftover_session`'s check. None when there is none; otherwise what was found
    and done for each. When any of them cannot be dealt with (a file refused, a group
    that needs a person), the others are still dealt with, and then RuntimeError names
    them all: the run must not start while a session may still run.
    """
    said, refused = [], []
    for pid_file in sorted(Path(runs_folder).glob(f"*/step-*/{PID_FILE}")):
        where = f"{pid_file.parent.parent.name} {pid_file.parent.name}"
        try:
            note = claude.stop_leftover(pid_file)
        except (ValueError, RuntimeError, OSError) as exc:
            refused.append(f"{where}: {exc}")
            continue
        if note:
            said.append(f"{where}: {note}")
    if refused:
        done = f" (dealt with: {'; '.join(said)})" if said else ""
        raise RuntimeError(f"a session an earlier run left may still run, and needs a person: "
                           f"{'; '.join(refused)}{done}")
    return "; ".join(said) or None


def step_outcome(ended: claude.SessionResult, plugin_dir: Path) -> StepOutcome:
    """The step's outcome from how its session ended. The first rule that matches wins:

    1. Stopped at your request: `stopped`.
    2. Never started (no `system/init` record, the clock ran out first included):
       `did_not_start`.
    3. A start record does not list the goals plugin from `plugin_dir` (or lists no
       plugins): `plugin_missing`. Every start record is checked: a later turn starts
       with one of its own.
    4. No `SessionStart` hook response, or one whose outcome is not a success:
       `hooks_missing`. The records do not say which plugin a hook came from, so every
       start hook must have succeeded.
    5. Otherwise the session starter's state, by `run_state.step_state`.

    Cost and tokens are None (unknown, so the loop charges the step's whole allotment)
    unless the record settles them:

    - A session cut off by its clock or by a stop: always unknown. A result record may
      be its last line, but the process ran on after it until it was stopped.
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
    if ended.state in ("timed_out", "stopped"):
        cost, tokens = None, None
    elif not end.get("started") and not end.get("session_records"):
        cost, tokens = 0.0, 0
    elif end.get("result_last"):
        cost, tokens = ended.cost_usd, _tokens(end)
    else:
        cost, tokens = None, None
    if ended.state == "stopped":
        state, detail = "stopped", ended.detail
    elif not end.get("started"):
        state = "did_not_start"
        detail = ended.detail if ended.state == "didnt_start" \
            else f"no init record ({ended.detail})"
    elif problem := _plugin_problem(end, plugin_dir):
        state, detail = "plugin_missing", problem
    elif problem := _hooks_problem(end):
        state, detail = "hooks_missing", problem
    else:
        state, detail = step_state(ended.state), ended.detail
    return StepOutcome(state=state, cost_usd=cost, tokens=tokens, seconds=ended.seconds,
                       session_id=session_id, detail=detail or ended.state)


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
    return None


def _is_uuid(text: object) -> bool:
    if not isinstance(text, str):
        return False
    try:
        return str(uuid.UUID(text)) == text.lower()
    except ValueError:
        return False


def _could_not_run(session: claude.SessionRequest, exc: OSError) -> claude.SessionResult:
    """How a session that `run_session` could not run ended, from whatever record it left:
    the program would not start, the log could not be opened, or the pid file could not be
    written (the session was stopped first)."""
    end = claude.session_ending(claude.read_jsonl(session.log_path))
    return claude.SessionResult(
        state="error" if end["started"] else "didnt_start", session_id=end["session_id"],
        cost_usd=end["cost_usd"], models_used=end["models_used"],
        detail=f"the session could not be run ({type(exc).__name__}: {exc.strerror or exc})",
        ending=end)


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
