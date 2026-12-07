# The runner seam and the test bench

[Back to the overview](../architecture.md)

Goals normally works *inside* your agent session: you (or the agent) run
`goals` commands, and the plugin's hooks watch. Two newer pieces start agent
sessions *from outside*: a small session starter in `src/goals/runner/`, and a
test bench in `bench/` that uses it. This page says what each does today and
what is only planned.

## BUILT and PLANNED at a glance

| Piece | Status | What it is today |
|---|---|---|
| `src/goals/runner/claude.py` | **BUILT** | Starts one headless Claude Code session and reports how it ended. The bench uses it, and so does the Claude Code agent below. |
| `bench/run.py`, `bench/report.py` | **BUILT** | Runs 10 small test goals on a cheap model and judges each with its own check. Run by hand, never in CI. |
| `src/goals/runner/ledger.py`, `src/goals/runner/decide.py` | **BUILT, only the loop calls them** | The decision core of the planned autopilot: a run's caps and ledger, and the rule for its next move. See [Decision core](#decision-core). |
| `src/goals/run_state.py`, `src/goals/runner/lock.py`, `src/goals/runner/stop.py` | **BUILT, only the loop calls them; the Claude Code agent also calls `step_state`** | What the decision core reads and what keeps a run safe: the goal reader, the per-goal lock, the stop file. See [Goal reader, lock and stop file](#goal-reader-lock-and-stop-file). |
| `src/goals/run_loop.py` | **BUILT, nothing calls it yet** | The loop: takes the lock, keeps the run's ledger, and starts agent steps one after another until the decision core says stop. The agent is passed in: the tests' scripted fake, or the Claude Code agent. See [The loop](#the-loop). |
| `src/goals/run_claude.py` | **BUILT, nothing calls it yet** | The Claude Code agent for the loop: one headless session per step, every policy passed in. See [The Claude Code agent](#the-claude-code-agent). |
| `goals run` | **BUILT, small** | Prints the next instruction for the agent (`build_mode_a_plan` in `src/goals/mode_a.py`). It does not start or control any agent process. |
| Unattended autopilot under the `goals run` name | **PLANNED, not built** | The command line that would pick the agent's policy and drive sessions through a goal with the loop, and a Codex agent. The code comment on `RUNNER_STEP_ENV` in `src/goals/agent_hooks.py` and the "Mode B standalone runner" section of `ROADMAP.md` describe it. |
| Seams the autopilot would use | **BUILT** | `GOALS_RUNNER_STEP` (the reply hook ignores runner prompts), `GOALS_UNATTENDED` (stricter proof), `GOALS_ENFORCE` with its caps (the Stop gate) |

## How to read this

- The first diagram shows one bench run, from the command you type to the saved
  verdict.
- The second diagram shows today's `goals run` next to the planned autopilot.
  Boxes whose label starts with PLANNED do not exist in the code.

## One bench run

```mermaid
flowchart TB
    main["bench/run.py main<br/>--all, --instance NAME, --runs N"]
    inst["bench/instances/NAME/instance.json<br/>goal sentence, scripted replies, limits"]
    tmp["New temp folder<br/>own GOALS_HOME, copy of the starting project, git init"]
    loop["run_instance<br/>first prompt is /goals:create GOAL"]
    next["next_move<br/>send, skip, nudge or stop each scripted reply"]
    starter["runner/claude.py run_session<br/>claude -p, own process group, clock and budget"]
    cc(["Claude Code<br/>--plugin-dir this checkout"])
    goalscli(["goals CLI on PATH"])
    step["results/STAMP-NAME-rN/stepN<br/>session log, copy of the files and goal log"]
    judge["judge and CHECKS<br/>one check function per test goal"]
    result["result.json<br/>pass, fail or void, with facts and cost"]
    report["bench/report.py<br/>one table from all saved runs"]
    main --> inst --> tmp --> loop
    loop --> next --> starter --> cc --> goalscli
    starter --> step
    step --> loop
    loop --> judge --> result --> report
```

What happens, in order:

1. `run_instance` makes a fresh temp folder with its own `GOALS_HOME`, so your
   real memory in `~/.goals` is not touched. It refuses a folder inside this
   repository or inside a few of your usual work folders (`assert_isolated`).
2. It copies only the starting project (never the hidden check), makes a git
   repository, and builds the environment: it removes `GOALS_ENFORCE`,
   `GOALS_MAX_TOKENS`, `GOALS_RUNNER_STEP`, `CLAUDE_CODE_SESSION_ID`,
   `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`
   (`DROP_ENV`), so outer settings cannot change the
   run, and so the scripted "yes" is recorded by the reply hook like a real reply.
3. The first step sends `/goals:create <goal sentence>`. Each later scripted
   reply goes through `next_move`, which can send it, hold it until a question is
   open, nudge a session that stopped too early, or end the run.
4. Each step is one call to `run_session`, with helper agents held to the model
   under test (`session_request`). It runs `claude -p` with a narrow
   list of allowed tools, `--plugin-dir` set to the Goals checkout under test,
   a dollar budget and a clock. A reply resumes the same session; a step marked
   `fresh_session` starts a new one. When the clock runs out, the whole process
   group is stopped.
5. After each step the run folder (session log, files, the goal's event log) is
   copied into `results/<stamp>-<name>-r<n>/step<n>/`.
6. `recheck` calls `judge`, which reads only the saved files. The verdict comes
   from the test goal's own check function in `CHECKS` (for example
   `check_cannot_pass`), never from Goals saying the goal is complete, and no
   model is asked. Facts read from the goal's log (phases accepted, reviews per
   phase, whether a reply was recorded) are saved beside the verdict.

Verdicts: **pass**, **fail**, or **void**. Void means the run cannot be judged,
for example Claude Code did not start, a session read a file under `bench/`
(the hidden checks), or the bench refused a `goals` command before the goal
reached a review. `--recheck` judges saved runs again with no model call.

Which code is tested: `--plugin-dir` supplies the commands, skills and hooks,
but they call whichever `goals` is first on `PATH`. Each result records both,
and the report warns when they differ (`code_under_test`).

## The session starter

`src/goals/runner/claude.py` is written with the standard library only and
imports nothing from the rest of Goals. The bench loads it by file path
(`_own_session_starter` in `bench/run.py`), so it always runs the copy in its
own checkout even when another `goals` is installed.

| Part | Function | Does |
|---|---|---|
| Request | `SessionRequest` | prompt, folder, model (None: no `--model`), plugin folder, allowed tools, budget, clock, log path, optional resume id and system-prompt note; for an unattended run also a session id, denied tools, a stop check with its poll interval, and a pid file |
| Command | `build_command` | `claude -p` with stream-json output and hook events included. A field left at its default adds no flag, so the bench's command is the same, byte for byte |
| Run | `run_session` | starts it in a new process group, waits for the clock (asking the stop check every poll, when one is given), writes stdout to the log |
| Stop | `stop_group` | the clock: SIGTERM, then SIGKILL, to the whole group. A stop request: SIGINT first, then the same two |
| Pid file | `write_pid_file`, `stop_leftover` | names the running session (pid, group, start time from `ps`, session id), removed once it ended; `stop_leftover` stops the session a dead runner left running, only when the record names the session id expected, its pid and group are one number above 1, not this process's own group, and that pid still exists in that group with the recorded start time |
| Read the end | `session_ending` | session id, cost, models used, budget hit, error; the token counters of `usage` and of `modelUsage`, the plugins of each start record, each hook's outcome, and whether a result record ends the stream |
| Outcome | `State` | `finished`, `budget_hit`, `timed_out`, `stopped`, `error`, `didnt_start` |

## Decision core

The first piece of the planned autopilot is plain code with no model, no clock
and no agent process. `src/goals/runner/ledger.py` holds a run's caps (money,
tokens, active hours, minutes per step, steps, failed reviews per phase, a stall
count; no defaults, at least a money or a token cap is required, and an
active-hours cap needs minutes per step too) and its
ledger: spend, active time, step and stall counts, failed reviews per phase,
session ids, where the run began in the goal's log, why it last ended, and one
record per step. A step is recorded as started before its
session runs, so after a crash the step with no result is charged its whole
allotment. The ledger is saved as sorted JSON through a temp file and a rename.
`src/goals/runner/decide.py` turns the ledger and the goal's state into one
decision with an exit code: `0` done, `2` needs you, `3` a cap hit, `4` stuck,
`5` an agent or tool error, `130` stopped by you, or continue. Its docstring
gives the order the rules are checked in. `after_step` updates the ledger after a
step in two halves: `close_with_outcome` adds what the step reported, and
`count_progress` updates the stall count and failed reviews from the goal read
before and after it. The loop calls them one by one, so it saves what a step spent
before it reads the goal.

## Goal reader, lock and stop file

The second piece gives the decision core real inputs and keeps a run safe. Only the
loop calls it (the Claude Code agent also calls `step_state`), and no command-line
option starts either.

- **Goal reader** (`src/goals/run_state.py`). `find_goal` picks the goal to run
  with the engine's own lookup (`active_goal_dir`), so the run and its agent
  sessions see the same goal. With no goal id it refuses when more than one goal
  in the folder is still in progress, and it refuses any goal other than the one
  the agent's own `goals` commands there would act on. `read_run_state` reads the
  goal's log once and builds the decision core's `RunState`: who the goal waits on
  comes from the same brief `goals check` and the Stop hook use. Failed reviews are
  counted by the review gate's own rule (`failed_review_count` in
  `src/goals/runtime.py`): since the phase was last accepted, and a review that
  waits on the person is not the agent failing, so it is not counted. They are
  counted only from where the run began (`since_event`, the log length from
  `event_offset`), so a review the goal failed long ago cannot stop a new run.
  The event count holds only events that record the agent's work, by the
  engine's own test (`is_work_record` in `src/goals/handoff.py`): the person's
  replies the reply hook records and session notes are left out. Every session
  is told to write a note before it stops, so a session that wrote nothing else
  still counts as silent. A goal that is paused or blocked is never driven on:
  unless it waits on you, its status takes the place of "the agent", and the
  decision core stops the run as stuck. A failed goal also ends as stuck, not
  done. `step_state` turns
  the session starter's end states into the decision core's. Reading writes
  nothing to the goal, its files or `GOALS_HOME`; like `goals check`, the brief
  runs `git status` in the repo's other worktrees, which can refresh git's own
  index there. The reader was the first module to join the runner to the engine: it
  sits with the views, as the loop and the Claude Code agent do, and the modules in
  `src/goals/runner/` still import nothing from the rest of Goals.
- **Lock** (`src/goals/runner/lock.py`). One lock per goal, a file holding the
  owner's pid, host and start time, so two runs never work one goal at once. It is
  taken with an exclusive create. A live owner is refused by name; a dead owner's
  lock is taken over under a second guard file, and only if it still holds the
  dead owner's record, so two runs that both find it dead cannot both take it. A
  garbled lock is refused and left for you to remove.
- **Stop file** (`src/goals/runner/stop.py`). You leave a file named `STOP` in the
  run's folder to ask it to stop; the run only checks whether it exists.

The loop keeps the lock and the stop file in the goal's own folder, under
`.agent-workflow/goals/<goal id>/runs/`, which git already ignores.

## The loop

The third piece, `src/goals/run_loop.py`, runs the steps. `run_loop` takes the
folder, an agent, a run id, the caps, a clock and a source of session ids, and
returns a `RunResult`: the final decision, the final ledger and the exit code. The
agent is any function that takes a `StepRequest` and returns a `StepOutcome`: the
tests' scripted fake, or the Claude Code agent (`run_claude.py`, below). No Codex
agent is built. Nothing in `src/goals/` calls the loop, and no command-line option
starts it. Every time and session id comes from what is passed in, so the same
script, caps, clock and ids give the same ledger file, byte for byte.

Files, all in the goal's `runs/` folder:

| File | What it is |
|---|---|
| `runner.lock` | The lock: one run at a time per goal. |
| `STOP` | A stop request, per goal. |
| `<run id>/ledger.json` | The run's ledger. Starting again with the same run id resumes the run. |
| `<run id>/step-0001/` | An empty folder the loop makes for step 1's own records; one per step. |

The order of work:

1. Check that `GOALS_UNATTENDED` is set in the loop's own process, the run id and
   any allotment given; find the goal and check its workspace. A run refused here
   writes nothing.
2. Take the lock, and hand the goal's `runs/` folder to `cleanup` (see step 3) before
   anything else. Load the run's ledger, or create it when there is none. A new run
   needs caps, and it saves where it began in the goal's log (`log_start`, the log's
   length then), so a resumed run counts failed reviews from the same place. Caps
   are fixed when a run is created: a start with other caps is refused, and a start
   with none uses the saved ones. A `log_start` past the end of the log is refused.
   A start refused here writes no file, but it may leave an empty `runs/` folder:
   taking the lock makes that folder.
3. Hand the goal's `runs/` folder to `cleanup`, when the caller gives one, before any
   ledger is read (for Claude Code, `stop_leftover_sessions`, which stops a session any
   run of the goal left running, whatever run id starts now). When a crash left a step
   of this run open, hand it to `recover` too, when the caller gives one; then charge
   the step its whole allotment, and save. What they say is kept: on the step charged,
   or in the reason the run ends with. A `cleanup` or `recover` that raises keeps the
   run from starting, and nothing is charged.
4. Before each step: check the lock is still this run's; the stop file; find the
   goal again and check its workspace; read the goal; decide. Then record the step
   as started and save, before the agent runs; run the agent; close the step with
   the figures it reported and save, before the goal is read, so a read that fails
   cannot lose what the step spent; read the goal; update the stall count and failed
   reviews and save; decide with the step's outcome.
5. At the end: save the ledger with why the run ended (`stop_reason`); if the run
   ended on the stop file and that save worked, remove the file; give the lock back.

**The lock** is read again before each step and before every save. If it no longer
holds this run's record, because someone removed it by hand or another run took it,
the run ends with exit 5 and writes nothing more, not even its final ledger or the
stop file: another run may own the ledger now. Checking before every save, not only
before a step, matters when the lock is taken while a step runs: the step's closing
save would otherwise write over the other run's ledger.

**The workspace check.** Before each step the loop runs the check `goals check`
starts with, `claim_worktree` in `src/goals/runtime.py`: the goal's folder must
still exist, and a goal on a git branch must still have that branch checked out.
That check writes nothing. It reads the goal's log and asks git for the repository
root and the current branch. `goals check` as a whole also writes the goal's
dashboard, so the loop calls only `claim_worktree`. A folder moved or a branch
switched ends the run before the next step, so the agent is not sent into commands
that would fail. If the goal's folder is gone, the loop does not make it again to
save the ledger; the reason says the ledger was not saved.

**Unattended.** Each step gets a new session id, and two environment additions in
its request: `GOALS_RUNNER_STEP=1`, so the reply hook records nothing the runner
types, and `GOALS_UNATTENDED=1`, so the engine is stricter with nobody watching. A
check that was never run (a manual one) or that always passes does not count, and
the first phase cannot be accepted without your yes on record. The loop reads the
goal between steps, so it must read it the way its agents do: it does not start
unless `GOALS_UNATTENDED` is set in its own process. It never sets it, and never
changes its own environment; the command that starts the loop will set it. Today
the setting does not change who the goal waits on, only what the engine accepts. A
test reads a goal whose first phase has no yes from you both ways, at five points,
and gets the same state each time; only accepting that phase differs. Requiring the
setting keeps the two reads from drifting apart if that changes.

**Allotments.** The prompt is `/goals:next` for every step. The caller may give the
first step of a start another prompt; whether that helps is not known yet. A step
may spend all the run has left under its money cap and its token cap (none for a
kind with no cap), unless the caller gives a share, which is cut to what is left.
There is no default share and no new limit number. A step's clock is
`step_minutes`, cut to the active time left. Because a step cut off by a crash is
charged its whole allotment, a crash charges everything the run had left, and the
run ends at its cap the next time it starts. A per-step share would avoid that,
but it is a number the owner must choose; a later slice may add one.

**The stop file** is checked before each step and right after one. Each step's
request also carries `should_stop`, which looks for it, so an agent can stop its
session while it runs and report the step as `stopped`. The step is closed with the
cost it reported, or charged its allotment when that is unknown, and the run ends as
stopped even if the file was removed in between. The run that honours a stop ends
with exit 130. It removes the file only after its final ledger is saved, so the next
start is not stopped at once; if that save fails, the file stays and the reason says
so. A run that ends for any other reason, Ctrl-C included,
leaves the file in place, and the next start honours it. A stop file left from
before is honoured the same way when a run starts.

**Ctrl-C** while the agent runs ends the run as stopped, exit 130. The ledger is
saved with a reason saying which step was left open, and the next start charges
that step its whole allotment. Nothing else that ends the process is caught.

**Failures.** Every expected failure ends the run with exit 5 and a plain reason,
never a traceback: `GOALS_UNATTENDED` is not set, the goal cannot be found or its
workspace is wrong, a git command fails, the goal's log cannot be read (any error
while reading it, such as a log the engine cannot replay), the ledger is damaged or
does not fit the goal's log, the caps are bad or differ from the saved ones,
another run holds the lock or it was lost, a save fails, the clock or the session id
source gives anything but a non-empty text (the clock is checked before the lock is
taken), or the agent raises or returns something that is not a good step outcome:
text for its state, text or nothing for its session id and detail, a whole number or
nothing for its tokens, and no figure too big to use. An agent that fails like that
leaves its step open, and the next start charges it its whole allotment, never also
what a bad outcome said. If the lock cannot be given back, the run ends with exit 5
too; the reason gives the run's own reason and the error, and the saved ledger keeps
the run's own reason.

**Starting again** on the same run id, after each kind of end:

| The run ended with | The next start |
|---|---|
| 0, done | Reports done at once. No step runs. |
| 2, needs you | Still needs you, at once, unless the goal changed: once the question is answered and closed, it goes on. |
| 3, a cap | Stops at the cap again at once. A saved run's caps cannot be raised: start a new run id with new caps. |
| 4, stuck | Stuck on stalls or on failed reviews: stops again at once, by design, because the saved counts are still at their caps. |
| 5, an error | Goes on. A start passes no step outcome, so a tool error is not blamed again. A step an agent left open is charged first, which with the default allotment reaches the cap. |
| 130, stopped by the stop file | Goes on: the run that stopped saved its ledger with nothing left open and removed the stop file. |
| 130, a step stopped at your request | The stopped step was charged its whole allotment: the Claude Code agent never counts a stopped session's cost as known. With no per-step share that is everything that was left, so the next start ends at the cap (exit 3), as after Ctrl-C. An agent that reports a stopped step's cost lets the next start go on. |
| 130, stopped by Ctrl-C | Ends at the cap (exit 3). Ctrl-C left a step open, and the next start charges it its whole allotment, which with no per-step share is everything that was left. |
| 130, stopped, but its final save failed | Stops again at once: the stop file is still there, because the run keeps it when it cannot save why it stopped. |

**Not tested, because nothing can do it yet:** the live reply flow, where your
answer reaches the session that asked. Stopping a step while it runs, a session left
running by a loop killed hard, and the plugin and hook checks are tested with the
Claude Code agent and stand-in `claude` scripts (`tests/test_run_claude.py`).

Not built yet: the command line, a Codex agent, `waiting.md`, telling you when a run
needs you, delivering your reply to the session that asked, and the default limit
numbers.
When the command line is built, it must never fork or turn itself into a background
process after the loop takes the lock: the lock holds the pid of the process that
took it, and a child with another pid would make it look dead and open to takeover.

**What an agent must do**, and where the Claude Code agent stands:

- Report cost 0.0 for a session that never started (no init record) when it knows
  that. A missing cost is charged the step's whole allotment, so otherwise a start
  failure burns the cap: exit 5, then exit 3 at the next start. *Done, when the log
  holds no record of a session at all; a session that left any record, but no start
  record, may have cost something and is charged its allotment.*
- Supply token figures before a token-only cap is useful. A missing figure is
  charged the whole allotment, so a token-only cap would end a run after one step.
  *Done: the larger of the two sums a result record gives.*
- Derive or require a money allotment under a token-only cap, and a clock when the
  caps set no `step_minutes`. The loop gives no money allotment without a money cap,
  and a clock only when `step_minutes` is set. *The Claude Code agent requires both:
  without them every step is refused, so a run under a token-only cap or with no
  `step_minutes` ends with exit 5 at its first step. The command must set them.*
- Merge `StepRequest.env` over the session's base environment, never pass it alone.
  *Done: over `base_env`, which the caller passes; the agent never reads its own
  process environment.*
- Not count on `GOALS_ENFORCE`, `GOALS_MAX_TOKENS` or `GOALS_MAX_PHASE_ATTEMPTS`
  being set on a step: the loop sets none of them. Whether steps get them is decided
  later, with the limit numbers.
- Deliver your reply in a step that runs without `GOALS_RUNNER_STEP`, resumed in the
  session that asked. Every loop step carries that variable, so the reply hook
  records nothing in it. Until that step exists, a goal waiting on your yes ends the
  run with exit 2.
- Expect a run whose agent never asks you and never gets the first phase accepted
  to step until its money cap, unless a stall limit is set. The stall limit is a
  number for the owner to choose.
- Expect the tool to overshoot the budget it is given by up to one turn. A crash
  then loses that excess, since an interrupted step is charged its allotment. *Not
  measured: no saved session reached its budget; it needs a paid probe.*
- Expect a session to outlive a loop that is killed hard: it runs in its own process
  group. *Handled when the caller passes `cleanup=stop_leftover_sessions`: the next
  start on the goal, whatever its run id, stops that session (from its pid file) before
  it reads a ledger. Only a loop killed hard (SIGKILL) leaves one: Ctrl-C stops the
  session on the way out. SIGTERM and SIGHUP end the loop without that clean-up today;
  the command must turn them into the Ctrl-C path.*

## The Claude Code agent

`src/goals/run_claude.py` is the loop's agent for Claude Code: each step is one
headless session through the session starter. Nothing calls it yet, and no
command-line option builds it.

**Inputs, none with a default.** `claude_agent` takes the model (None: no `--model`,
the tool picks), the allowed tools (at least one), the denied tools (may be empty),
the environment a session starts from (`base_env`), the plugin folder, the extra
folder (`--add-dir`), the `claude` program and how often a stop is looked for. The
module makes none of these choices and never reads its own process environment; the
command will. Fixed in the session starter, as for the bench: settings from the
project only (`--setting-sources project,local`), edits accepted, no permission
prompts.

**A step.**

1. Refused, as `did_not_start` with cost 0.0 and tokens 0, when the session would
   have no budget, no clock or an id the tool does not take, or could not be found
   again after a crash: no usable `ps` to read a process's start time; no money
   allotment;
   less than one cent once rounded down to whole cents (`--max-budget-usd` takes two
   decimals, so the allotment is rounded down, never up past it); no step clock;
   a session id that is not a UUID (`claude --help` says `--session-id` takes only
   one).
2. The session: the step's prompt, its folder as the working folder, the loop's
   session id (`--session-id`), the budget, the step's clock, `StepRequest.env` laid
   over `base_env`, and in the step's log folder the record `session.jsonl` and the
   pid file `session.pid`. The stop check is asked every poll; a yes sends SIGINT to
   the session's group, then SIGTERM, then SIGKILL.
3. The outcome (`step_outcome`), first rule that matches:

| The session | The step |
|---|---|
| was stopped at your request | `stopped` |
| has no start record (`system/init`), its clock ran out first included | `did_not_start` |
| has a start record that does not list the goals plugin from the plugin folder | `plugin_missing` |
| has no `SessionStart` hook response, or one that did not succeed | `hooks_missing` |
| otherwise | its state by `step_state` |

Cost and tokens are unknown (None), so the loop charges the step's whole allotment,
unless the record settles them:

| The session | Cost and tokens |
|---|---|
| was cut off by its clock or by a stop, ended by a signal from outside (a negative exit code), or could not be run to its end by the session starter | unknown, always: a result record may be its last line, but the process ran on after it until it was stopped |
| never started, and its log holds no `system`, `assistant`, `user` or `result` record | 0.0 and 0: the program failed before a session began |
| ended with a result record as its log's last line | that record's figures |
| anything else (no result record, or a later turn began after it) | unknown |

Tokens are the larger of two sums in that record: the four counters
of `usage`, and the same four of every model in `modelUsage` (input, output, cache
writes, cache reads; not the cache splits, thinking tokens, limits or request
counts).

**A session left running.** A loop that is killed hard leaves its session running in
its own process group, and its pid file in place. Pass
`cleanup=stop_leftover_sessions` to `run_loop`: every start on the goal, whatever its
run id, then looks for such sessions before it reads its own ledger. A pid file sits
where a session could edit it, so it is trusted only this far:

- Only the step a run's ledger shows started and never closed is looked at, and only
  its own `session.pid`. A pid file anywhere else (a closed step, a run with no ledger,
  a ledger that is a symlink or cannot be loaded, a run folder that is a symlink) is
  never acted on; it is named in the note the run keeps.
- The step's folder and the run's folder must not be symlinks; the pid file must be a
  regular file owned by this user that no one else may write to.
- The record's session id must be the one the ledger gave that step, its pid and
  group the same number above 1, not this process's own group, and it must hold the
  start time `ps` gave when it was written.

(`recover=lambda step, folder: stop_leftover_session(folder, step.session_id)` does the
same for the open step of the run being resumed only.) Then:

| What the pid file names | What happens |
|---|---|
| a pid that exists (running, or ended and not yet reaped) in that group, with the recorded start time | its whole group is stopped: SIGTERM, then SIGKILL |
| a pid in another group, or with another start time | a later process given the pid: left alone |
| a pid that is gone, with no process left in its group | it had ended; the file is removed |

**Needs a person** (exit 5, nothing charged or signalled, the pid file kept for you):
an open step's pid file that is damaged or fails the checks above (the session it
should name may still be running); a pid whose start time cannot be read again; and a
session whose own process is gone while its group still has processes. Nothing ties those to the session any more, and the pid file sits where a
session could have edited it, so the run does not guess: look at the group it names,
stop what belongs to the session, then remove the file.

**What saved session records show** (from earlier bench runs; field names and shapes
only):

- The start record (`system/init`) lists `plugins`, each with `name`, `path`,
  `source` and `version`. A plugin loaded with `--plugin-dir` has the source
  `<name>@inline` and the folder given as its path. No start record had a field for
  plugins that failed to load.
- One session can hold several start and result records: a background task reporting
  back starts another turn. Each result's `total_cost_usd` covers the session so far
  and equals the sum of `costUSD` over `modelUsage`. Across resumes of one session
  id it never went down: a resumed session's figures include its earlier runs.
- With `--include-hook-events`, each hook run gives a `system/hook_started` and a
  `system/hook_response` record, with `hook_event` (such as `SessionStart`),
  `hook_name` (`SessionStart:startup` for a new session, `SessionStart:resume` for a
  resumed one) and `hook_id`; the response adds `outcome`, `exit_code`, `output`,
  `stdout` and `stderr`. `success` was the only outcome seen. Order: the
  SessionStart hook, then the UserPromptSubmit hook, then the start record; at the
  end the Stop hook, then the result record, the last line. No hook record names the
  plugin it came from.
- The reply hook's records hold no prompt text (its `output` and `stdout` were empty
  every time). What it received shows in the goal's log instead: a
  `user_message_recorded` event from `user-prompt-hook`, whose `text` was the reply
  as sent.
- The result record's `usage` has `input_tokens`, `output_tokens`,
  `cache_creation_input_tokens` and `cache_read_input_tokens`, with nested parts that
  repeat them. `modelUsage` gives, per model, `inputTokens`, `outputTokens`,
  `cacheCreationInputTokens`, `cacheReadInputTokens`, the 5-minute and 1-hour cache
  splits, `thinkingTokens`, `webSearchRequests`, `costUSD`, `contextWindow` and
  `maxOutputTokens`. The `usage` sum matched the `modelUsage` sum in about half the
  results and was lower in the rest, never higher, hence the larger of the two.

**Needs a paid probe** (no saved record shows it, so the agent does not rely on it):

- Whether `--session-id` makes the session take that id, and how it combines with
  `--resume` (and `--fork-session`). The ledger keeps the id the start record
  reports.
- What `--max-budget-usd 0.00` does (the agent never sends it), and how far past its
  budget a session goes: no saved session reached its budget.
- Whether a session sent SIGINT writes a result record that covers all it spent. The
  agent does not rely on one: a stopped step is charged its allotment even when a
  result record ends its log.
- What a start record shows for a plugin that fails to load, what a hook response
  shows for a hook that fails, and how to tell the goals plugin's SessionStart hook
  from another plugin's or the project's.
- That `--disallowedTools` after `--allowedTools` works as meant: no saved session
  used it.
- Whether helper agents still running when the result record is written go on
  billing after it, and whether anything ever follows the result record in a session
  that ends by itself. The agent counts a cost as known only when the result record
  is the last line.

**The command must** (the slice that builds the agent and starts the loop):

- Give a money cap (or a per-step share) and `step_minutes`, and a session id source
  that gives UUIDs, or every step is refused.
- Pass `cleanup=stop_leftover_sessions` to `run_loop`, so a session a dead run left
  running is stopped before the next start does anything. A test in that slice should
  pin it.
- Install SIGTERM and SIGHUP handlers that take the Ctrl-C path (raise
  `KeyboardInterrupt`), so a loop told to end stops its session on the way out instead
  of leaving it running.
- Deny the capped session any write under the goal's `runs/` folder: its ledgers, the
  lock, the stop file and the pid files are what the run charges, stops and trusts.
  That is the real fix; the clean-up's checks above are defence in depth, not a
  sandbox.
- Charge a step that resumes a session (to deliver your reply) what the session's
  totals grew by, not the totals, which include the earlier runs.

## Today's `goals run` and the planned autopilot

```mermaid
flowchart LR
    today["goals run<br/>cli.py run"]
    plan["mode_a.build_mode_a_plan"]
    text["Prints the next instruction<br/>for you or the agent to paste"]
    auto["PLANNED: unattended autopilot<br/>command line, Codex agent"]
    loop["run_loop.py<br/>BUILT, nothing calls it yet"]
    agent["run_claude.py<br/>BUILT, nothing calls it yet"]
    starter["runner/claude.py<br/>BUILT, used by the bench and run_claude.py"]
    env["PLANNED: sets GOALS_RUNNER_STEP<br/>on the sessions it starts"]
    hook["Reply hook records nothing<br/>while it is set, BUILT"]
    gate["GOALS_UNATTENDED proof rules<br/>BUILT"]
    stop["GOALS_ENFORCE Stop gate and caps<br/>BUILT"]
    today --> plan --> text
    auto -.-> loop
    auto -.-> agent
    agent --> starter
    auto -.-> env -.-> hook
    auto -.-> gate
    auto -.-> stop
```

The dashed arrows are planned connections. The loop puts `GOALS_RUNNER_STEP=1` and
`GOALS_UNATTENDED=1` in each step's request, and the Claude Code agent passes them to
its session, but nothing starts the loop with that agent yet.

## Tests

- `tests/test_runner_claude.py` tests the session starter with stand-in
  programs: the bench's command byte for byte, the new flags, a stop request
  (SIGINT first, SIGTERM for a session deaf to it), the pid file, and stopping a
  session left running by a runner killed hard.
- `tests/test_run_claude.py` tests the Claude Code agent: the session it starts,
  the budget rounding, the steps it refuses, a table of how a session's end becomes
  a step's outcome, and four runs of the real loop with stand-in `claude` scripts
  (a stop asked for mid-step, a missing plugin, and a loop killed hard, then
  started again under the same run id and under another).
- `tests/test_run_decision_core.py` tests the ledger and the decision rules
  with no process and no model; its only files are ledgers in a temp folder.
- `tests/test_run_goal_state.py` tests the goal reader on real goals in temp
  folders, the hooks called as plain functions, and checks that a read changes no
  file. `tests/test_run_lock.py` and `tests/test_run_stop.py` test the lock and
  the stop file; a few lock tests start small Python processes that take the lock,
  never an agent.
- `tests/test_run_loop.py` tests the loop on real goals in temp folders, driven by
  a scripted fake agent that may call the engine (record a decision, ask you, fail
  a review, accept a phase). It covers each cap, each kind of end and starting
  again after it, the failures that end a run with exit 5, a goal log damaged five
  ways, a lock removed or taken mid-step, Ctrl-C, crashes at three points in a step,
  and one run in a child process that is killed mid-step and then resumed. No model
  and no agent process.
- `tests/test_bench.py` tests the check functions and the runner on saved runs
  in `tests/fixtures/bench/`, with no model call. These run in CI; the live
  bench does not.

## Box to file and function

| Box | File | Function or constant |
|---|---|---|
| Bench entry | `bench/run.py` | `main`, `run_instance` |
| Test goals | `bench/instances/*/instance.json` | goal, replies, limits |
| Isolation | `bench/run.py` | `assert_isolated`, `run_env`, `DROP_ENV` |
| Reply script | `bench/run.py` | `next_move`, `NUDGE`, `MAX_NUDGES` |
| Judge | `bench/run.py` | `judge`, `recheck`, `CHECKS`, `verdict`, `runner_faults` |
| Report | `bench/report.py` | `main`, `render` |
| Session starter | `src/goals/runner/claude.py` | `run_session`, `build_command`, `session_ending`, `stop_leftover` |
| Claude Code agent | `src/goals/run_claude.py` | `claude_agent`, `step_outcome`, `stop_leftover_sessions`, `stop_leftover_session`, `_check_pid_file` |
| Run ledger | `src/goals/runner/ledger.py` | `Caps`, `Ledger`, `start_step`, `charge_interrupted`, `save_ledger` |
| Decision core | `src/goals/runner/decide.py` | `decide`, `after_step` (`close_with_outcome`, `count_progress`), `Decision` |
| Goal reader | `src/goals/run_state.py` | `find_goal`, `read_run_state`, `event_offset`, `step_state` |
| Run lock | `src/goals/runner/lock.py` | `acquire_lock`, `hold_lock`, `release_lock` |
| Stop file | `src/goals/runner/stop.py` | `request_stop`, `stop_requested`, `clear_stop` |
| Run loop | `src/goals/run_loop.py` | `run_loop`, `StepRequest`, `RunResult` |
| `goals run` today | `src/goals/cli.py`, `src/goals/mode_a.py` | `run`, `build_mode_a_plan` |
| Reply-hook seam | `src/goals/agent_hooks.py` | `RUNNER_STEP_ENV`, `record_user_prompt` |
| Unattended seam | `src/goals/gates.py` | `unattended_run` |
