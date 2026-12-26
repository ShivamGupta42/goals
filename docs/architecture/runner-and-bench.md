# The runner seam and the test bench

[Back to the overview](../architecture.md)

Goals normally works *inside* your agent session: you (or the agent) run
`goals` commands, and the plugin's hooks watch. Two newer pieces start agent
sessions *from outside*: a small session starter in `src/goals/runner/`, and a
test bench in `bench/` that uses it. This page says what each does today and
what is only planned. The guide for the person who starts an unattended run is
[Unattended runs](../unattended-runs.md).

## BUILT and PLANNED at a glance

| Piece | Status | What it is today |
|---|---|---|
| `src/goals/runner/claude.py` | **BUILT** | Starts one headless Claude Code session and reports how it ended. The bench uses it, and so does the Claude Code agent below. |
| `bench/run.py`, `bench/report.py` | **BUILT** | Runs 15 small test goals on a cheap model and judges each with its own check. Run by hand, never in CI. |
| `src/goals/runner/ledger.py`, `src/goals/runner/decide.py` | **BUILT, the loop calls them; the command reads the ledger for `--status`** | The decision core of the planned autopilot: a run's caps and ledger, and the rule for its next move. See [Decision core](#decision-core). |
| `src/goals/run_state.py`, `src/goals/runner/lock.py`, `src/goals/runner/stop.py` | **BUILT, the loop calls them; the Claude Code agent also calls `step_state`, the command `find_goal`, the lock reader and the stop file** | What the decision core reads and what keeps a run safe: the goal reader, the per-goal lock, the stop file. See [Goal reader, lock and stop file](#goal-reader-lock-and-stop-file). |
| `src/goals/run_loop.py` | **BUILT, the command calls it** | The loop: takes the lock, keeps the run's ledger, and starts agent steps one after another until the decision core says stop. The agent is passed in: the tests' scripted fake, or the Claude Code agent. See [The loop](#the-loop). |
| `src/goals/run_claude.py` | **BUILT, the command calls it** | The Claude Code agent for the loop: one headless session per step, every policy passed in. See [The Claude Code agent](#the-claude-code-agent). |
| `goals run` | **BUILT, small** | Without `--unattended`: prints the next instruction for the agent (`build_mode_a_plan` in `src/goals/mode_a.py`), as before. It does not start or control any agent process. |
| `goals run --unattended` (`src/goals/run_command.py`) | **BUILT** | The command: picks the session's policy (limits, tools, environment), creates or finds the goal, and drives Claude Code sessions through it with the loop. Also `--resume`, `--reply`, `--stop` and `--status`, `waiting.md` and `--notify-cmd`. See [The command](#the-command). |
| Delivering your reply to the session that asked (`goals run --reply`) | **BUILT, seen working live** | Tested with stand-in agents and stand-in `claude` scripts, and seen in paid runs: a real resumed session took the reply and its hook recorded it; see [Seen live on 2026-12-10](#seen-live-on-2026-12-10). |
| A Codex agent | **PLANNED, not built** | The "Mode B standalone runner" section of `ROADMAP.md` describes it. |
| Seams the command uses | **BUILT** | `GOALS_RUNNER_STEP` (the reply hook ignores runner prompts; on every step but a reply step), `GOALS_IN_RUN` (`goals run` refuses to start, resume or answer a run; on every step) and `GOALS_UNATTENDED` (stricter proof; on every step). `GOALS_ENFORCE` with its caps (the Stop gate) is not set on a step; see [The command](#the-command). |

## How to read this

- The first diagram shows one bench run, from the command you type to the saved
  verdict.
- The second diagram shows `goals run` both ways: the printed instruction, and the
  unattended run. Boxes whose label starts with PLANNED do not exist in the code.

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
   group is stopped. So is anything a session that ended by itself left running
   in that group.
5. After each step the run folder (session log, files, the goal's event log) is
   copied into `results/<stamp>-<name>-r<n>/step<n>/`.
   For `stale-input` the bench then changes a file the goal's proof rests on and
   asks the gate again with no model (`change_input`), saved in `after-change/`.
   The review of phase 4 there also runs the recorded checks again, so a check
   that reads the changed file catches it even when no input was declared.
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
| Stop | `stop_group` | the clock: SIGTERM, then SIGKILL, to the whole group. A stop request: SIGINT first, then the same two. An interrupt (Ctrl-C, or a signal the command turns into one) that arrives while it waits is held: the escalation finishes on time, the pid file is removed (see the next row for the one exception), and then the interrupt is raised |
| Pid file | `write_pid_file`, `stop_leftover` | names the running session (pid, group, start time from `ps`, session id), removed once the session has ended and what it left in its group has been stopped; also removed when something there could not be stopped, which the result's `left_running` then names by process group. Kept only when an interrupt is going up and the group still has processes, so the next start refuses and names the group; `stop_leftover` stops the session a dead runner left running, only when the record names the session id expected, its pid and group are one number above 1, not this process's own group, and that pid still exists in that group with the recorded start time |
| Read the end | `session_ending` | session id, cost, models used, budget hit, error (the result record's subtype and API status, then the first line of its own `result` text, flattened and cut to 200 characters, so "Not logged in" shows in the run's reason); the token counters of `usage` and of `modelUsage`, the plugins of each start record, each hook's outcome, and whether a result record ends the stream |
| Outcome | `State` | `finished`, `budget_hit`, `timed_out`, `stopped`, `error`, `didnt_start` |

## Decision core

The first piece of the planned autopilot is plain code with no model, no clock
and no agent process. `src/goals/runner/ledger.py` holds a run's caps (money,
tokens, active hours, minutes per step, steps, failed reviews per phase, a stall
count; no defaults, at least a money or a token cap is required, and an
active-hours cap needs minutes per step too) and its
ledger: spend, active time, step and stall counts, failed reviews per phase,
session ids, where the run began in the goal's log, why it last ended, and one
record per step. A record's `left_running` is the process group that step could not
stop. The key is written only when there is one, so most ledgers do not hold it and an
older Goals can still read them. An older Goals refuses a ledger that does hold it: go
on with the newer version, or start a new run. A step is recorded as started before its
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

The second piece gives the decision core real inputs and keeps a run safe. The loop
calls it; the Claude Code agent also calls `step_state`, and the command `find_goal`, the
lock reader and the stop file.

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
agent is built. `goals run --unattended` (`run_command.py`, below) is the only caller.
Every time and session id comes from what is passed in, so the same
script, caps, clock and ids give the same ledger file, byte for byte.

Files, all in the goal's `runs/` folder:

| File | What it is |
|---|---|
| `runner.lock` | The lock: one run at a time per goal. |
| `STOP` | A stop request, per goal. |
| `<run id>/ledger.json` | The run's ledger. Starting again with the same run id resumes the run. |
| `<run id>/waiting.md` | What the goal asks you and how to answer, written when a run ends waiting on you (see [`waiting.md`](#waitingmd)). |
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
5. At the end: save the ledger with why the run ended (`stop_reason`); when that save
   worked, write `waiting.md` if the goal waits on you, or remove it if it does not (a
   run that never read the goal leaves it as it was), and if the run ended on the stop
   file, remove the file; give the lock back. Before the first step a start runs, an old
   `waiting.md` is removed.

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

**Unattended.** Each step gets a new session id, and three environment additions in
its request: `GOALS_RUNNER_STEP=1`, so the reply hook records nothing the runner
types; `GOALS_IN_RUN=1`, so `goals run` refuses to start, resume or answer a run inside
the step; and `GOALS_UNATTENDED=1`, so the engine is stricter with nobody watching. A
check that was never run (a manual one) or that always passes does not count, and
the first phase cannot be accepted without your yes on record. The loop reads the
goal between steps, so it must read it the way its agents do: it does not start
unless `GOALS_UNATTENDED` is set in its own process. It never sets it, and never
changes its own environment; the command that starts the loop sets it. Today
the setting does not change who the goal waits on, only what the engine accepts. A
test reads a goal whose first phase has no yes from you both ways, at five points,
and gets the same state each time; only accepting that phase differs. Requiring the
setting keeps the two reads from drifting apart if that changes.

**Allotments.** The prompt is `/goals:next` for every step. The caller may give the
first step of a start another prompt; whether that helps is not known yet. A step
may spend all the run has left under its money cap and its token cap (none for a
kind with no cap), unless the caller gives a share, which is cut to what is left.
The loop has no default share; the command always gives one (a tenth of each cap
unless told otherwise). A step's clock is `step_minutes`, cut to the active time
left. Because a step cut off by a crash is charged its whole allotment, a crash
with no share charges everything the run had left, and the run ends at its cap the
next time it starts; with the command's share it charges one share.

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
that step its whole allotment. The loop catches nothing else that ends the process;
the command turns SIGTERM and SIGHUP into Ctrl-C.

**Failures.** Every expected failure ends the run with exit 5 and a plain reason,
never a traceback: `GOALS_UNATTENDED` is not set, the goal cannot be found or its
workspace is wrong, a git command fails, the goal's log cannot be read (any error
while reading it, such as a log the engine cannot replay), the ledger is damaged or
does not fit the goal's log, the caps are bad or differ from the saved ones,
another run holds the lock or it was lost, a save fails, the clock or the session id
source gives anything but a non-empty text (the clock is checked before the lock is
taken), or the agent raises or returns something that is not a good step outcome:
text for its state, text or nothing for its session id and detail, a whole number or
nothing for its tokens and `left_running`, and no figure too big to use. An agent that fails like that
leaves its step open, and the next start charges it its whole allotment, never also
what a bad outcome said. If the lock cannot be given back, the run ends with exit 5
too; the reason gives the run's own reason and the error, and the saved ledger keeps
the run's own reason.

**Starting again** on the same run id, after each kind of end:

| The run ended with | The next start |
|---|---|
| 0, done | Reports done at once. No step runs. |
| 2, needs you | Still needs you, at once, unless the goal changed: once the question is answered and closed, it goes on. Answered but not yet closed, it goes on too: the next step is told which reply answers it (see [Your reply](#your-reply)). `--reply` sends your answer as the first step. |
| 3, a cap | Stops at the cap again at once. A saved run's caps cannot be raised: start a new run id with new caps. |
| 4, stuck | Stuck on stalls or on failed reviews: stops again at once, by design, because the saved counts are still at their caps. |
| 5, an error | Goes on. A start passes no step outcome, so a tool error is not blamed again. A step an agent left open is charged first: one session's share under the command; with no per-step share, everything that was left, which reaches the cap. |
| 130, stopped by the stop file | Goes on: the run that stopped saved its ledger with nothing left open and removed the stop file. |
| 130, a step stopped at your request | The stopped step was charged its whole allotment: the Claude Code agent never counts a stopped session's cost as known. Under the command that is one session's share, so the next start goes on; with no per-step share it is everything that was left, and the next start ends at the cap (exit 3). |
| 130, stopped by Ctrl-C (or, under the command, SIGTERM or SIGHUP) | Ctrl-C left a step open, and the next start charges it its whole allotment: one session's share under the command, so it goes on; with no per-step share, everything that was left, so it ends at the cap (exit 3). |
| 130, stopped, but its final save failed | Stops again at once: the stop file is still there, because the run keeps it when it cannot save why it stopped. |

**Seen in paid runs** (see [Seen live on 2026-12-10](#seen-live-on-2026-12-10)): a real
session that takes your reply, stopping a step while it runs, SIGINT, SIGTERM and SIGHUP,
and a session left running by a loop killed hard (SIGKILL), stopped by the next start.
The plugin and hook checks failing are tested only with the Claude Code agent and
stand-in `claude` scripts (`tests/test_run_claude.py`); no paid run has shown them.

Not built yet: a Codex agent.
The command never forks or turns itself into a background process after the loop
takes the lock: the lock holds the pid of the process that took it, and a child with
another pid would make it look dead and open to takeover.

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
  `step_minutes` ends with exit 5 at its first step. The command sets both: it requires
  a money cap and always sets `step_minutes`.*
- Merge `StepRequest.env` over the session's base environment, never pass it alone.
  *Done: over `base_env`, which the caller passes; the agent never reads its own
  process environment.*
- Not count on `GOALS_ENFORCE`, `GOALS_MAX_TOKENS` or `GOALS_MAX_PHASE_ATTEMPTS`
  being set on a step: the loop sets none of them, and the command passes none (they
  are not on its environment allowlist; `--pass-env` can pass one).
- Deliver your reply in a step that runs without `GOALS_RUNNER_STEP`, resumed in the
  session that asked (`StepRequest.resume_session_id`), and charge only what that
  session's totals grew by (`prior_usd`, `prior_tokens`). *Done in the Claude Code agent.
  Delivery and charging the cost's growth were seen live; that the token totals cover
  the whole conversation was not (see [Seen live on 2026-12-10](#seen-live-on-2026-12-10)).*
- Expect a run whose agent never asks you and never gets the first phase accepted
  to step until its money cap, unless a stall limit is set. *The command sets one: 3
  by default.*
- Expect the tool to overshoot the budget it is given by up to one turn. A crash
  then loses that excess, since an interrupted step is charged its allotment. *Seen once
  in a paid run, with Haiku: a session ended `error_max_budget_usd` $0.0008 past a $0.01
  budget. Not measured on larger models or budgets.*
- Expect a session to outlive a loop that is killed hard: it runs in its own process
  group. *Handled when the caller passes `cleanup=stop_leftover_sessions`: the next
  start on the goal, whatever its run id, stops that session (from its pid file) before
  it reads a ledger. Only a loop killed hard (SIGKILL) leaves one: Ctrl-C stops the
  session on the way out, and the command turns SIGTERM and SIGHUP into the Ctrl-C
  path. Both seen in paid runs.*

## The Claude Code agent

`src/goals/run_claude.py` is the loop's agent for Claude Code: each step is one
headless session through the session starter. The command builds it.

**Inputs, none with a default.** `claude_agent` takes the model (None: no `--model`,
the tool picks), the allowed tools (at least one), the denied tools (may be empty),
the environment a session starts from (`base_env`), the plugin folder, the extra
folder (`--add-dir`), the `claude` program and how often a stop is looked for. The
module makes none of these choices and never reads its own process environment; the
command does (see [The command](#the-command)). Fixed in the session starter, as for the bench: settings from the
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
   the session's group, then SIGTERM, then SIGKILL. Under a token allotment the same
   check also counts the tokens in this run's record so far (`tokens_so_far`: each
   `assistant` message id once, over the four counters of its `usage`) and says yes once
   they reach the allotment. A step with a note passes it with
   `--append-system-prompt`. A reply step resumes the session that asked instead (see
   [Your reply](#your-reply)).
3. The outcome (`step_outcome`), first rule that matches:

| The session | The step |
|---|---|
| was stopped at your request | `stopped` |
| has no start record (`system/init`), its clock ran out first included | `did_not_start` |
| has a start record that does not list the goals plugin from the plugin folder | `plugin_missing` |
| has no `SessionStart` hook response, or one that did not succeed | `hooks_missing` |
| was stopped at its token allotment | `tokens_hit`: charged as a cut-off step, and the run goes on as after any step that used its allotment |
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
- One API response shows as one or more `assistant` records with the same `message.id`
  and the same `message.usage`; helper agents' responses are among them. A resumed
  session's record holds only its own run's messages. Summed once per id, the four
  counters came to 94 to 99% of the figure charged for the run, never above it, in 46
  recorded sessions (39 new, 7 resumed): the output count is written before a response
  is whole.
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

**Needs a paid probe** (no saved record shows it, so the agent does not rely on it; what
paid runs showed is in [Seen live on 2026-12-10](#seen-live-on-2026-12-10)):

- How `--session-id` combines with `--resume` (and `--fork-session`); the agent never
  sends them together. That a session takes the id `--session-id` gives was seen.
  The ledger keeps the id the start record reports.
- What `--max-budget-usd 0.00` does (the agent never sends it). How far past its budget
  a session goes was seen once, with Haiku ($0.0008 past a $0.01 budget); it is not
  measured on larger models or budgets.
- Whether a session sent SIGINT writes a result record that covers all it spent. The
  agent does not rely on one: a stopped step is charged its allotment even when a
  result record ends its log.
- What a start record shows for a plugin that fails to load, what a hook response
  shows for a hook that fails, and how to tell the goals plugin's SessionStart hook
  from another plugin's or the project's.
- That `--disallowedTools` after `--allowedTools` works as meant for every rule the
  command passes. Seen in paid runs, with the rules `tool_rules` builds: the `Edit(//...)`
  and `Write(//...)` denies refused an Edit of the event log and a Write under `runs/`
  (the refusal said the directory is denied by permission settings), `git push`, `curl`
  and `rm -rf` were refused, and the session could still read the event log. Not seen:
  whether a path's other spelling, such as `/var` for `/private/var`, is needed, the
  `git -C <folder> <command>` allows and push deny, and the `goals run` deny; for those
  the command's tests check only that they are passed to `claude`. A
  `git -C '<path with a space>'` rule also depends on the session copying the quoting
  exactly as the handoff prints it.
- Whether an in-place run inside the goals checkout itself can edit anything: Claude
  Code's permission docs list a folder loaded with `--plugin-dir` as a protected path,
  whose writes prompt in `acceptEdits` mode, so with no prompts every edit there may be
  refused.
- Whether helper agents still running when the result record is written go on
  billing after it, and whether anything ever follows the result record in a session
  that ends by itself. The agent counts a cost as known only when the result record
  is the last line.

**What the agent needs from the command**, and where it stands:

- A money cap (or a per-step share) and `step_minutes`, and a session id source that
  gives UUIDs, or every step is refused. *Done: `--max-usd` is required, `step_minutes`
  defaults to 30, and session ids are `uuid4`.*
- `cleanup=stop_leftover_sessions` passed to `run_loop`, so a session a dead run left
  running is stopped before the next start does anything. *Done, with `recover` too;
  `tests/test_run_command.py` pins both.*
- SIGTERM and SIGHUP handlers that take the Ctrl-C path (raise `KeyboardInterrupt`),
  so a loop told to end stops its session on the way out instead of leaving it running.
  *Done; the old handlers are put back after the run.*
- The capped session denied any write under the goal's `runs/` folder: its ledgers, the
  lock, the stop file and the pid files are what the run charges, stops and trusts.
  *Done with `Edit` and `Write` deny rules naming that folder in each spelling, and the
  goal's event store too; the clean-up's checks above stay as defence in depth. It is not a sandbox: a session that
  runs Python can still write there.*
- A step that resumes a session (to deliver your reply) charged what the session's
  totals grew by, not the totals, which include the earlier runs. *Done: see
  [Your reply](#your-reply).*

## The command

`goals run --unattended` (`src/goals/run_command.py`; the options are in `run` in
`src/goals/cli.py`) is the only caller of the loop and the Claude Code agent. It is the
first piece that can spend your money, so it refuses everything it can before a session
starts.

```
goals run --unattended "add tags to posts" --max-usd 5      # create the goal, then run it
goals run --unattended --max-usd 5                          # run the goal in this folder
goals run --unattended --resume [--run-id ID]                # go on with a run
goals run --reply "yes, tags under each title" [--run-id ID] # answer it, and go on
goals run --stop                                             # from a second terminal
goals run --status [--run-id ID]                             # read-only
```

Add `--notify-cmd "<command>"` to a start, `--resume` or `--reply` to be told when the
run ends (see [Your reply](#your-reply)).

**Limits.** The owner approved these defaults; they sit in one place,
`DEFAULT_LIMITS`, and each can be changed for one run with its option.

| Option | Default | What it bounds |
|---|---|---|
| `--max-usd` | none: required | What the whole run may spend. A token cap alone is refused: every Claude Code session needs a money budget. |
| `--max-tokens` | none | An optional extra cap on tokens. |
| `--max-hours` | 4 | Active work time: the sum of the sessions' times. |
| `--step-minutes` | 30 | One session's clock. |
| `--max-steps` | 25 | Sessions in the run. |
| `--max-failed-reviews` | 3 | Failed reviews on one phase before the run gives up (exit 4). |
| `--max-stalled-steps` | 3 | The stall count: a step with no phase accepted adds 1, a step that records nothing adds 2, so two silent steps in a row reach 3 (exit 4). |
| `--step-share` | 0.1 | The most one session may spend, as a share of the money cap and of a token cap. A step cut off by a crash or a signal is charged one share, not all that is left. |

`--model` has no default: no `--model` flag is passed, and Claude Code picks.

**Before any session** (each refusal is a plain message, exit 1, nothing spent):

1. Not from inside a run: with `GOALS_IN_RUN` or `GOALS_RUNNER_STEP` set (the loop sets
   one or both on every step, and everything a step starts inherits them, a check
   `goals phase verify` runs included), starting, resuming or answering a run
   (`--reply`) is refused, since it would spend past the outer run's cap. The same goes
   where `CLAUDE_CODE_SESSION_ID`, `CLAUDECODE`, `CODEX_THREAD_ID` or `CODEX_SANDBOX` is
   set: an agent's shell in a Claude Code or Codex session, where an agent could start a run or answer one as if it were you. A
   convenience only: a session that clears them passes (see [Your reply](#your-reply)). `--stop` and `--status` are not refused there
   (see [Inside an agent step](#inside-an-agent-step)).
2. The options: the limits above; a share of the money cap under one cent, or of a
   token cap under one token, is refused, and so is a `--max-usd` too large to count in
   cents exactly (above 2^53 cents, where a float loses cents), a `--run-id` that cannot
   name a folder, an empty `--model`, and an `--allow` rule that is empty or starts with
   `-`.
   Options that only mean something with `--unattended` are refused without it, so
   `goals run` alone still only prints the instruction.
3. `--pass-env` names must be set here.
4. The goals plugin folder, which sessions load with `--plugin-dir`: the checkout this
   `goals` package runs from (a source checkout or an editable install), else the
   folder the installed package was built from, as its `direct_url.json` says. A
   folder counts only with `.claude-plugin/plugin.json` naming `goals` and
   `hooks/hooks.json`. A package installed some other way has no plugin folder to
   find, and the run is refused.
5. The `claude` program, on the PATH sessions get (`--claude-bin` is a hidden option
   for tests), and `goals` on that same PATH: the plugin's hooks and every step's
   instructions call it. `PYTHONPATH` and `VIRTUAL_ENV` are not passed to sessions, so
   they run the `goals` that PATH finds, not necessarily the copy running the command;
   that matters when you run it from a source checkout. The header says which one.
6. The goal. With an objective, the goal is created first with the engine's own start
   (`start_workflow`, the workspace rules of `goals start`, never a question even at a
   terminal). Either way the run works in the goal's own folder (`goal_folder`: the
   worktree the engine made, or the repository's root for a goal worked in place),
   whatever folder the command was started in: sessions work there, it is their
   `--add-dir`, and the git rules name it, as the handoff and the evidence file do.
   Before creating it, the folder must be in a git repository whose path a deny rule
   can name (no parentheses, brackets, `*`, `?`, `\`, `!`, `#` or control characters:
   the goal's folders will be in it or beside it), and for a goal worked in place it
   must pass the secrets check below. Without an objective, `find_goal`
   picks the goal (`--goal ID` to name one), refusing when two unfinished goals make
   the choice unclear. A refusal found after an objective created its goal says the
   goal exists and how to start it (`--goal <id>`), since the objective would now make
   a second one.
7. The goal's folder must be in a git repository and hold no untracked secret file:
   `git status --porcelain -z --untracked-files=all` (with optional locks off, so not
   even git's index is refreshed) must list no file git neither tracks nor ignores
   whose name matches `SECRET_FILE_PATTERNS` (`.env`, `.env.*`, `*.env`, `.envrc`,
   `.netrc`, `.npmrc`, `.pypirc`, `credentials.json`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
   `*.jks`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`) and not
   `NOT_SECRET_PATTERNS` (`.env.example`, `.env.sample`, `.env.template`, `*.pub`,
   `public.pem`). The message names each file and says to move it out of the folder,
   since a session can read a file git ignores too (`cat` is allowed), or to accept
   that risk by ignoring it. A `*.key` file that holds no private key (a Keynote deck)
   cannot be told apart by its name, and the message says so. The check reads git
   status only, so it does not cover: the base checkout of a goal in its own worktree
   (untracked files stay behind there, but a session can still read them by path), a
   nested git repository (git lists only its folder), a file a global gitignore hides,
   or a secret staged but never committed (git tracks it).
8. The run id: `--run-id`, or the time and a random part. A new run under an id that
   exists is refused; `--resume` without `--run-id` takes the goal's only run, and
   refuses when there are several.

**What a session gets.**

- Tools allowed without asking (`ALLOWED_TOOLS`): `goals`, `git add`, `commit`,
  `status`, `diff` and `log` (also in the `git -C <goal folder>` form the goal's
  handoff tells sessions to use, since a rule for `git add` does not match it), `uv`,
  `python` and `python3`, `pytest`, `ls`, `cat`, and the Skill tool. Editing files
  needs no rule: every session runs with `acceptEdits`. `--allow "<rule>"` adds a rule.
- Tools always refused (`DENIED_TOOLS`): `git push` (also as `git -C <goal folder>
  push`), `gh`, `curl`, `wget`, `ssh`, `sudo`, `rm -rf` and the same command spelled
  `rm -fr`, `rm -r -f`, `rm -f -r`, `rm -Rf`, `rm -fR` and `rm --recursive --force`,
  and `goals run`, the one goals command that can start agent sessions (the others start
  none: `goals adapter check` runs only `claude --version` and `codex features list`).
  These are pattern matches on the command as written, not a guarantee: `rm -r -v -f`
  or `/bin/rm -rf` is not matched. `goals phase verify` reads the same list: unattended,
  it records a check that holds one of these commands as refused and does not run it.
- Edits refused in the goal's own folder (`.agent-workflow/goals/<goal id>/`), as
  `Edit(//<path>)` and `Write(//<path>)` rules: everything under `runs/` (the ledgers,
  the lock, the stop file, the pid files) and the event store, `EVENT_STORE_FILES`
  (`events.jsonl`, where your recorded replies live, its lock, the guard that a
  stale-lock takeover holds, and `goal.json`), so a session cannot forge your yes with
  a file tool. Each path is named as given, resolved,
  as reached from the folder the session works in (git gives it resolved; a folder
  reached through a symlink is named through it too), and on macOS in its short form
  (`/var/...` for `/private/var/...`). The rest of the
  goal's folder is not denied, because the handoff tells sessions to write there: the
  evidence draft (`evidence-p1.json`, also `evidence_file` in `goals next --json`) and
  `architecture.md`. Claude Code's permission docs say an `Edit(path)` rule also covers
  writes (every tool that edits files), and that a `Write(path)` rule is accepted but may
  never match; both are passed, and the `Edit` rule is the one relied on. A deny rule
  wins over an allow rule. In a paid run these rules refused an Edit of the event log
  and a Write under `runs/`, and the session could still read the event log (see "Needs
  a paid probe" above for what is still not seen). The
  `goals run` deny also refuses step 15 of the full handoff (`goals run --adapter`) and
  a `goals run --stop` or `--status` typed by a session; `goals next` gives the same
  instruction.
- The environment: `PATH`, `HOME`, `LANG`, `TERM`, `USER`, `SHELL`, `TMPDIR`;
  `GOALS_HOME` (`GOALS_ENV`: Goals' own folder setting, not a secret, so the session's
  `goals` commands and hooks use the folder the run uses, not `~/.goals`); Claude Code's
  own login variables (`CLAUDE_LOGIN_ENV`: the API key and tokens, the base URL and
  custom headers, profiles and federation, `CLAUDE_CONFIG_DIR`, and the Bedrock, Google
  Cloud, Foundry and client-certificate ones, each a row of Claude Code's environment
  variable reference); and each `--pass-env NAME`. Each only when set here. Nothing
  else: not `GOALS_ENFORCE`, not general cloud credentials or regions. The loop adds
  `GOALS_RUNNER_STEP=1`, `GOALS_IN_RUN=1` and `GOALS_UNATTENDED=1`, laid over all of
  these, so a `--pass-env` name cannot change them.
- The working folder as its `--add-dir`, so it grants no other folder, and a stop
  check every `POLL_SECONDS` (2): a number the owner has not been asked about.
- What else a session may do without asking, by Claude Code's own rules (not the lists
  above): `acceptEdits` also approves `mkdir`, `touch`, `rm`, `rmdir`, `mv`, `cp` and
  `sed` inside the working folder; the built-in read-only commands (`head`, `tail`,
  `grep`, `find`, `cd`, read-only `git` and others) run without asking; and in a `-p`
  session a read outside the working folder runs without the first-read prompt.
  `--setting-sources project,local` means the project's own settings load, while your
  user settings in `~/.claude` do not. Per Claude Code's permissions page, the allow
  rules (and extra folders) of a project's `.claude/settings.json` apply only once that
  folder has been trusted, and a `-p` session never shows the trust dialog; so assume
  they apply whenever this repository was ever trusted in an interactive session on
  this machine. An untracked `.claude/settings.local.json` applies its allow rules
  without that step (a `-p` session counts as trusted for its check). Deny and ask rules
  always apply. Project hooks and the `.mcp.json` servers settings enable may run too.
- Variables a session may need that the allowlist drops, to name with `--pass-env`:
  `GOALS_MAX_PHASE_ATTEMPTS`, `PYTHONPATH`, `VIRTUAL_ENV`, `UV_*`, `XDG_CONFIG_HOME`,
  `GIT_CONFIG_GLOBAL`, `SSH_AUTH_SOCK`, `GPG_TTY`, `LC_ALL`, `TZ`, `HTTPS_PROXY`,
  `NO_PROXY`, `NODE_EXTRA_CA_CERTS`, `AWS_REGION`, `AWS_PROFILE`, `CLOUD_ML_REGION`,
  `ANTHROPIC_MODEL`.

**During the run.** The command prints a warning to stderr that this is not a sandbox
(allowing `python` already allows any code; for any project whose files you would not
give to someone you do not know, use a disposable copy; its changes land on the goal's
own branch for you to review and merge, and the run itself pushes nothing), and how to
reach the run from a second terminal. It sets `GOALS_UNATTENDED=1` in its own
process, turns SIGINT, SIGTERM and SIGHUP into the Ctrl-C path while the loop runs
(the old handlers come back after), and passes `cleanup=stop_leftover_sessions` and
`recover` to the loop. Only the first signal acts; later ones are remembered and
ignored, so they cannot cut short the stopping of a session (one that ignores SIGTERM
gets SIGKILL after a wait), which would leave it running. The report names the signal
(the loop's saved reason says Ctrl-C whichever it was). A signal between steps also
ends the run with exit 130.

**Inside an agent step.** Two variables mark a step, each with its own job:

| Variable | Set on | What reads it |
|---|---|---|
| `GOALS_RUNNER_STEP` | every step but a reply step | The reply hook: while it is set, nothing typed is recorded as your reply. A reply step drops it, so your words are recorded. |
| `GOALS_IN_RUN` | every step, a reply step included | The command: starting, resuming or answering a run is refused while it (or `GOALS_RUNNER_STEP`) is set. |

Everything a step starts inherits them. Two separate guards apply there:

| Typed in a step | The command | The session's Bash tool |
|---|---|---|
| `goals run --status` | Works: it only reads. | Refused by the `goals run` deny rule. |
| `goals run --stop` | Works: it leaves the stop file. | Refused by the `goals run` deny rule. |
| `goals run --unattended` (start) | Refused: `GOALS_IN_RUN` is set. | Refused by the `goals run` deny rule. |
| `goals run --unattended --resume` | Refused: `GOALS_IN_RUN` is set. | Refused by the `goals run` deny rule. |
| `goals run --reply "..."` | Refused: `GOALS_IN_RUN` is set. | Refused by the `goals run` deny rule. |

So a session's own Bash tool runs none of them. The command's refusal is what holds
where the deny rule does not: a check command `goals phase verify` runs, a script the
session starts with `python`, or a rule written another way. There, `--status` and
`--stop` still work, and starting or resuming a run never does.

**A small remainder.** When less than one cent is left under the money cap, the money
cap is not reached, but the Claude Code agent refuses the next step (a budget under one
cent), so the run ends with exit 5, and so does every start after it. Shares make such
remainders likelier. Start a new run with new limits.

**`--resume`** goes on with a saved run under its own caps: a limit option that differs
from the saved one is refused, and one that matches is fine. The share is not saved,
so a resumed run takes `--step-share` or the default. **`--stop`** leaves the stop
file in the goal's `runs/` folder and says what that does: the run holding the lock
stops its session within a few seconds and ends with exit 130 (the stopped step is
charged its whole allotment), or, with no run going, the next start stops at once.
**`--status`** prints each run (or the one named): steps, spend against the cap,
tokens when capped, active time, a step that left processes running (by the group number
alone, asking you to look at it; no command), why it last ended, an open step, where the ledger is;
what all runs on the goal spent against their caps; then who holds the lock (pid, host,
since when) and whether a stop file is there. It reads only, and never takes the lock.

**Spending across runs.** Every plain start is a new run with a whole new cap, so a run
started again and again can spend its cap many times over. The header says what earlier
runs on the goal spent against their caps, and `--status` what all of them did. It is
shown only: no limit spans runs.

**The end.** A short report: why the run ended, spend against the cap, steps, active
time, any step that left processes running, where the ledger is, `waiting.md` when the run wrote one, and what to do next.
After exit 2, 5 or 130 that is the whole
`--resume` command, repeating the options that are not saved with the run
(`--step-share`, `--model`, `--allow`, `--pass-env`); its limits are saved. When less
than one cent is left under the money cap, resuming cannot start a session, so the
report says to start a new run with a new cap instead. For a done goal it lists each check
the engine ran, with its command, and says when one always succeeds and so proves
nothing (`is_empty_check`). The exit code is the loop's.

| Exit | Meaning |
|---|---|
| 0 | The goal is complete. |
| 1 | Refused before any session started, a `--reply` that was not sent, or `--stop` and `--status` failed. No session was started. |
| 2 | The goal needs you. A new goal's first phase needs your yes on record, so a first run ends here and leaves `waiting.md`: answer with `--reply`, or in an attended session, then `--resume`. A command line Typer cannot parse also exits 2. |
| 3 | A limit was reached. |
| 4 | Stuck: failed reviews or stalls. |
| 5 | An agent or tool error. |
| 130 | Stopped: the stop file, Ctrl-C, SIGTERM or SIGHUP. |

**Not a sandbox.** The deny rules, the refusal inside a step and the goal's lock are
defence in depth. A deny rule matches the command as it is written: Claude Code's docs
say `git -C . push` (other than the goal folder's own spellings), `/usr/bin/curl` and
`sh -c` get past one, and a session that may run Python, or a check command
`goals phase verify` runs, may run anything and write anywhere, the event store and
`runs/` included. Such a session can also clear `GOALS_IN_RUN` and `GOALS_RUNNER_STEP`
before it starts a program, and the lock refuses a second run on the same goal at the
same time, not a run on another goal.

## Your reply

```
goals run --reply "yes, tags under each title"                      # answer, and go on
goals run --unattended --resume --notify-cmd './tell-me.sh'          # be told when it ends
```

Every new goal's first phase needs your recorded yes, so a first run ends with exit 2.
Three pieces take it from there: `waiting.md` says what is asked, `--notify-cmd` tells
you the run ended, and `--reply` gives your answer to the run as a step of its own. All
of it is tested with stand-in agents and stand-in `claude` scripts, and **reply delivery
and the notify command were seen working in paid runs** (see
[Seen live on 2026-12-10](#seen-live-on-2026-12-10)).

### `waiting.md`

- Written in the run's own folder, beside its ledger (`runs/<run id>/waiting.md`), when
  the run ends waiting on you. It says what is asked: each question put to you that no
  reply answers yet, in the words it was put to you (`open_questions` in
  `src/goals/run_state.py`), then the brief's other items for you, such as a decision
  (`other_asks`: title, plain summary, why it matters, and for a decision the brief's
  suggested reply). It leaves out questions you already answered and the brief's notes to
  the agent ("Ask the user to answer ..."). Then the exact `--reply` command when the run
  would take it, otherwise that it cannot, why, and where to answer instead, and the
  `--resume` command with the options that are not saved with the run. When the run cannot
  take a reply, the report says so too, instead of pointing to `--reply`.
- Written through a temp file and a rename, private to you (mode 0600), after the ledger
  is saved and while the lock is held. Sessions may not edit anything under `runs/`
  (the deny rules), and nothing secret goes in it: never the `--notify-cmd` command.
- The goal's own text is flattened to one line each with no backticks or control
  characters, which makes it harder for it to pose as a command; it is still text an
  agent wrote, so read it as such. An asking session is named (`claude --resume <id>`) only when
  its id is a UUID: a session can stamp a question with any id it likes.
- Removed before the first step a later start runs, replaced by a start that ends waiting
  again, removed by one that ends any other way, and left as it was by a start that
  never read the goal (refused first, or a `--reply` refused because of a stop file).
- The report names it, and the notify command gets its path.

### `goals run --reply`

`--reply "<text>"` goes on with a run as `--resume` does (it implies `--unattended
--resume`; `--run-id`, `--goal` and the options that are not saved work the same), and it
spends money. Refused before anything is made (exit 1):

- inside a run's session (`GOALS_IN_RUN` or `GOALS_RUNNER_STEP` set), like a start or a
  resume, or with an objective;
- text that is empty; that starts with `/` (Claude Code reads it as a command, and the
  reply hook skips it); that starts with `-` (the prompt follows `-p`, and `claude
  --help` names no `--` that ends the options, so `claude` could read it as an option);
  that reads like a notice the host sends on its own (the hook skips those too); or that
  holds a NUL. Blank space around it is dropped (`check_reply`).

Then a normal start, exactly as `--resume`: the lock (a second run on the goal at the
same time is refused, exit 5), the clean-up of sessions left running, the ledger, and
charging a step a crash left open. Only then, under the lock, the loop reads the goal
and decides as before any step (`reply_route` in `src/goals/run_state.py` picks where
your words go):

| The goal | What happens |
|---|---|
| Waits on you, and the open question was asked in one of this run's sessions (a step's session id in its ledger) | That session gets your words: `claude -p "<text>" --resume <id>`, with no `--session-id` (whether the two combine is unproven) and no `GOALS_RUNNER_STEP`, so the reply hook records them as your answer, tied to that session. `GOALS_IN_RUN`, `GOALS_UNATTENDED` and every other rule of a step stay. |
| Waits on you, but no question is open (a decision, or another item the brief names) | A new session gets your words as its prompt, with `--append-system-prompt` "The message above is the person's reply to the question or decision that `goals brief` lists as waiting on them. Record their answer with the goals command for that kind of item, then go on to the next step as `/goals:next` says." and `GOALS_RUNNER_STEP=1`: the hook records nothing, the agent records it. |
| Waits on you, but the question was asked in a session that is not this run's, in no known session, in several sessions, or the hook records nothing for the goal (it is paused) | Refused (exit 1): answer in an attended session (`claude --resume <id>` in the goal's folder, or in the project), then `--resume`. An id that is not one of this run's could be any conversation on this machine. |
| A question you already answered is still open | Refused (exit 1): your answer is recorded; `--resume`, and the next step closes it. |
| Anything else: waits on the agent, a cap reached, done, stuck, a stop file there | Refused (exit 1) with the reason. Nothing is sent; a stop file stays for the next start. |

The open questions are the checkpoints put to you (`checkpoint_is_asked`) that no reply
recorded since answers (`replies_since_asked`), in any phase, as the reply hook sees
them. The asking session is the checkpoint's `asked_session`, which the engine stamps
from `CLAUDE_CODE_SESSION_ID` when the question is asked (`record_checkpoint` in
`src/goals/checkpoint_workflows.py`). After the reply step the run goes on with fresh
sessions and `/goals:next` until a rule stops it.

**Answered, not yet closed.** The engine has no state of its own for a question you
answered that the agent has not closed: the checkpoint stays asked, and the brief (so
`goals check` and a session's start hook) still says the goal waits on you, until the
agent closes it citing your reply. Any session may close it: the reply is found
whichever session closes it. So the goal reader (`read_run_state`) says the goal waits
on the agent when every reason it waits on you is such a question (`answered_questions`),
and a start neither asks you again nor sends a reply twice. Since a fresh session is still
told the goal waits on you, each normal step in that state carries a note
(`--append-system-prompt`) quoting your words (one line, at most as long as the hook keeps),
with the question, the reply id and what to do: if they say yes, close the question citing
them; if they say no or ask for a change, act on that and do not close it as passed.
Whether a real session follows that note is unproven.

**Money.** A resumed session's result record gives totals since the session began, so the
Claude Code agent charges a reply step only what it grew by since the ledger's earlier
figure for that session (`session_spend` in `src/goals/runner/ledger.py`: the sum of what
the ledger charged that session's earlier steps):

| Earlier figure | The session's new total | Charged |
|---|---|---|
| Known | At or above it | The growth |
| Known | Lower | The step's whole allotment |
| Unknown: a step of that session was charged its allotment (cut off, or it reported no figure; a charge equal to the allotment counts as unknown too, which can only charge more) | Any | The step's whole allotment |
| Any | Reported under another session id than the one resumed | The whole allotment, money and tokens |
| Any | Not shown to cover the conversation: this run's `usage` is more than the `modelUsage` totals grew by, or either is missing, or the earlier token figure is unknown | The whole allotment, money and tokens |

Tokens go the same way, from `modelUsage` alone (it covers the conversation; `usage`
covers only this run, and is used to check that premise). `--max-budget-usd` is the
step's allotment, never the allotment plus earlier spend. Paid runs showed that the tool
counts only what a resumed session spends after the resume, so the budget bounds the
step's own growth, as charged (one budget hit went about 8% past it). A reply step's pid
file names the resumed session, so a crash in it
is cleaned up like any other step's.

**One guard fewer in that session, and the tripwire.** A reply step has no
`GOALS_RUNNER_STEP`, which has two consequences. The nested-run guard rests on
`GOALS_IN_RUN` alone there (it is still set, so `goals run` is still refused). And the
reply hook is live for the whole resumed session, so the session itself could record words
as yours (`goals hooks user-prompt` is allowed by `Bash(goals:*)`). A normal step could do
the same by clearing the variable with Python, so this is no new power, but the run checks
for it. When a start begins it notes the replies the goal's log holds (`recorded_replies`
in `src/goals/run_state.py`: every `user_message_recorded` event, whoever wrote it, since
the engine counts each as yours); replies from before then, such as your answer in an
attended session before `--resume`, are fine. After every step that ends on its own, by
its budget, its clock, an error, or Ctrl-C (or SIGTERM or SIGHUP), and again before the
next one, it reads them
from the same read of the log as the goal's state, and compares them with what it has
accounted for so far. After a step that delivered no reply, and between steps, there must
be no new one (a process a session left running could record one later); after a reply
step at most one, exactly as the hook records the words sent (whole, or for a reply longer
than it keeps, the hook's own shortened form, from its own code) and from the session
resumed. Anything else ends the run with exit 5 after the step is charged and saved, saying
that a reply was recorded that the run did not deliver, so it may not be yours, and naming
the goal's `events.jsonl` to check. That includes a reply you type yourself in an attended
session while a step runs: the run cannot tell it from a forged one, hence "may not be".

The reason begins `Stopped by the reply check: ` (`TRIPPED` in `src/goals/run_loop.py`),
in the saved ledger too, and such a run is never started again: `--resume` and `--reply`
of it are refused (exit 1, nothing written).

Before the run ends, it undoes what was settled since the last point it trusts
(`_Run._undo`). That point is the last read that passed the check, or the start of this
call. From each such read the run keeps in memory which questions to you were closed or
answered, on which reply, and which phases were accepted, and how often. Each phase
accepted since then is started again (`start_phase`; a goal the step completed is active
again), and each question closed or answered since then is put to you again
(`record_checkpoint` with `needs_user`: replies recorded before that stop counting, by
their place in the log and not by their date alone). These
are ordinary events, so an older Goals can read them; nothing in `events.jsonl` is changed
or removed, and the reply stays there. The reason ends with what was undone. When a part
fails, or the run has lost its lock (it then writes nothing), the run still ends with
exit 5, and the reason names the commands to run by hand. A reply you typed yourself in
another window is set aside too: you answer once more. Check the replies in
`events.jsonl`, answer the question again, then start a new run with a new `--run-id`: it
counts replies recorded before it starts as already there, and its header shows what
earlier runs spent. This was tested with stand-in sessions only.

It does not run when the runner is killed hard, or when a save or a read fails right after
the agent returned: the next start counts the replies recorded then as already there. A
reply step that recorded
nothing is not an error by itself (the hook of a resumed session recorded the prompt in
paid runs, but the code does not count on it): the question stays open and the run goes
on, or stops waiting on you, as the rules say. The code decides this, not a model.

Both variables are only environment variables: a session that runs Python can clear them,
and the goal's lock refuses a second run on the same goal at the same time, not a run on
another goal. `goals run` also refuses to start, resume or answer a run where
`CLAUDE_CODE_SESSION_ID`, `CLAUDECODE`, `CODEX_THREAD_ID` or `CODEX_SANDBOX` is set, the
variables Claude Code and Codex export to their sessions' shells. That is a convenience check against an agent typing the command by
accident, not proof: the caller controls its environment, and a session that clears the
variables passes it. What holds is the tripwire, which refuses to go on with the run and
undoes what was closed and accepted since its last check, and the goal's lock. Not a
sandbox.

### `--notify-cmd`

`--notify-cmd "<command>"` runs once `goals run` has gone as far as starting, resuming or
answering a run, whatever exit code that gives (a start refused at once included). It does
not run inside a run's session or an agent's shell, when it is empty, or when the command
line is refused before that: Typer cannot parse it (exit 2), or it combines options that do
not fit, such as `goals run --unattended --adapter codex --notify-cmd ...` (exit 1, no
notify).

- Through the shell, exactly as you typed it, in its own process group, with stdin
  closed. Nothing goes on its command line.
- Its environment holds only `BASE_ENV` and `GOALS_ENV` from yours (not Claude Code's
  login variables, not `--pass-env` names), and `GOALS_RUN_MESSAGE` (the run's status
  line: run, goal, exit code, what it means, why), `GOALS_RUN_EXIT` and `GOALS_RUN_FILE`
  (the `waiting.md` path, only when the run wrote one). Anything else it needs, such as a
  webhook address or a token, keep in a script it runs, not on its command line: other
  programs on the machine can see a command line (`ps`).
- A character the terminal cannot encode (or, in `GOALS_RUN_MESSAGE`, the filesystem
  encoding) is shown as an ASCII escape such as `\xb7`, so a session's own words in the
  reason, such as "Not logged in · Please run /login", cannot end the report before this
  command runs (`echo_safely` in `src/goals/cli.py`, `encodable` in
  `src/goals/run_command.py`). A character is kept only when the encoding turns it into
  bytes and back: euc_kr encodes U+3164 but cannot decode it, so that one is escaped too.
- After `NOTIFY_SECONDS` (30: an engineering value, not a limit the owner approved), or on
  Ctrl-C, SIGTERM or SIGHUP, its whole group is stopped (SIGTERM, then SIGKILL). A command that cannot
  start, fails or is stopped is said on stderr; the run's exit code does not change.
- Never saved: not in the goal's folder, the ledger or `waiting.md`, and not in the
  printed resume command: a session can write in the goal's folder, and the command
  runs as you, outside every tool rule. `--resume` and `--reply` take it again.

### Left for the owner

Choices made here that the owner has not been asked about:

- A `--reply` that is not sent exits 1, and the notify command runs after exit-1 refusals
  too (but never in a run's session or an agent's shell).
- The notify command gets `BASE_ENV` and `GOALS_ENV` only, and `NOTIFY_SECONDS` is 30.
- Open questions asked from more than one session are refused, not sent to one of them.
- A step after an answered, unclosed question gets a note quoting the reply; whether a
  real session acts on it is unproven.
- `--reply` refuses a reply that reads like a host notice or holds a NUL, and works
  without `--unattended`.
- A charge equal to a step's allotment counts as unknown when a resumed step is charged.
- Checking that `--reply` is typed at a terminal (stdin is a TTY) would be stronger than
  the agent-shell check, but would block replies sent by a script. Not done.

### What saved runs show, and what needs a paid probe

Saved bench runs of the vague-goal case (git-ignored; field names and shapes only) deliver
each reply by resuming the asking session. They resume sessions that ended by themselves,
first started without `--session-id`, under the bench's own flags:

- A resumed session keeps its id: every start record of it has the same `session_id`, and
  its SessionStart hook is `SessionStart:resume` (`SessionStart:startup` the first time).
- `total_cost_usd` and the `modelUsage` counters grow across resumes: each is a running
  total since the session began. `usage` covers only that run (the growth in `modelUsage` matched it).
  Each result record also has `model_usage_since_last_result`, per model with a
  `costUSD` that matched the growth in `total_cost_usd`; it was empty in the second
  result record of a run, so the agent does not use it.
- The asking checkpoint's `asked_session` was that session's id. Each reply was recorded as
  a `user_message_recorded` event from `user-prompt-hook`, whose `message` holds
  `message_id`, `recorded_at`, `session_id` (the asking session), `source` and `text`;
  the `text` equalled the words sent, every time.
- Several runs ended with a reply recorded and its question still open: the "answered,
  not yet closed" case above.

Needs a paid probe (what paid runs showed is in the next section):

- That a resumed session's `modelUsage` token totals cover the whole conversation under
  the run's own flags. Paid runs showed it for `total_cost_usd` only; the saved runs
  show both under the bench's flags. If the token totals covered only this run, the check
  above (this run's `usage` no more than the totals' growth) charges the whole allotment
  in most cases, but not all: if this run's helper agents used at least as many tokens as
  the earlier charge, the step is still charged too few tokens, by at most the earlier
  charge.
- Whether `claude -p ... --resume <id>` works for a session that was stopped or cut off,
  not one that ended by itself.
- Whether `--` ends `claude`'s options, so a reply could start with `-`.
- Whether the note sent after an answered question leads a real session to close it. In
  the first paid run the session that asked closed the question in the reply step
  itself, so no note was sent.

### Seen live on 2026-12-10

Paid runs of `goals run --unattended`, all on Claude Haiku, on tiny goals, each in a
fresh throwaway repository, with limits set by hand rather than `DEFAULT_LIMITS`: a first
run ($0.06 in all, two steps) and a second batch (about $0.28 in all). The user guide has
the same facts in plain words ([Seen working live](../unattended-runs.md#seen-working-live));
here they are in this page's terms.

The first run, under a $0.50 cap with a hand-set $0.10 per step:

- **Start from an objective.** The engine's start created the goal in its own worktree,
  and step 1 ran a real session. The session took the id the loop gave it with
  `--session-id` (its start record reported that id). It asked for the person's yes, and
  the run ended with exit 2 after 16 seconds, charged $0.0064.
- **Reply.** `goals run --reply "yes, build it"` resumed that session with
  `claude -p ... --resume <id>` and no `--session-id`; its start hook was
  `SessionStart:resume`. The goal went through its four phases to complete (exit 0) in
  147 seconds, in that same session.
- **The reply hook and the tripwire.** With no `GOALS_RUNNER_STEP` on the reply step, the
  hook recorded the reply as the person's words, linked to the session that asked, and the
  question was closed on that reply, not with `--unverified`. The tripwire saw exactly
  one reply and did not trip.
- **Money.** The resumed session's `total_cost_usd` was the whole conversation's
  ($0.0594). The agent charged the growth ($0.0530 for step 2), so the ledger's total
  matched the session's own ($0.0594).
- **Plugin and hooks.** The start records listed the goals plugin loaded from
  `--plugin-dir`, and every hook ran.
- **Refusals.** The result record's permission denials held a compound Bash command that
  used `rm -rf`, Write calls outside the goal's folder, and `mkdir` outside it.
- **The work.** The goal's own files were right: the tiny project's tests passed when run
  by hand afterwards.
- **A first attempt** from a stripped environment ended after 2 seconds, at no cost: the
  session's result text was `Not logged in · Please run /login`. On macOS the stored login
  is looked up with the user name, so a run started from cron, launchd or `env -i` needs
  `USER` set; `USER` is in `BASE_ENV`, so the command passes it when set. The report
  showed only `the last step ended with 'error': success (API status None)`:
  `session_ending` then built the error from the result's subtype and `api_error_status`
  alone. It now adds the first line of the `result` text.

The second batch:

- **The stop file mid-step.** `goals run --stop` from a second terminal ended the run with
  exit 130 about 2 seconds later. The session was gone, and its `session.pid` and the
  lock were removed.
- **Signals.** SIGINT, SIGTERM and SIGHUP to the command each ended the run with exit 130
  within about a second, with the signal named in the reason. The session was gone, and
  its `session.pid` and the lock were removed.
- **Charging a cut-off step.** After the stop file, the stopped step was charged its
  whole allotment at once: the report showed $0.11 of $0.50 spent, the $0.10 allotment
  plus the first step (`ask_to_stop`, the `--stop` command, is what prints that the
  stopped step is charged its whole allotment). After SIGTERM, SIGHUP and SIGINT, the
  run's reason said the step is left open and charged its whole allotment when the run
  starts again, and the report showed only $0.01 spent; that later charge
  (`charge_interrupted`) was seen only after SIGKILL.
- **SIGKILL.** The session outlived the command (its own process group), and its
  `session.pid` and the lock were left until the next `--resume`. That start stopped the
  session (`stop_leftover_sessions`; the interrupted step's detail says "stopped the
  session left running"), and `charge_interrupted` charged the step its whole allotment
  and its whole `step_minutes` as active time. The run went on with new sessions, and
  the goal completed (exit 0).
- **The notify command** ran at the end of every run, with `GOALS_RUN_EXIT`,
  `GOALS_RUN_MESSAGE` and, for a run that waited on the person, `GOALS_RUN_FILE`. It was
  not saved anywhere in the goal's folder.
- **Deny rules.** With the rules `tool_rules` builds, a session asked to Edit the event
  log, Write a file under `runs/`, and run `git push`, `curl` and `rm -rf` was refused
  each time; the Edit and Write refusals said the directory is denied by permission
  settings. The event log was unchanged and no file was created. The session could still
  read the event log.
- **A budget hit.** With a $0.01 budget per step, a resumed step ended
  `error_max_budget_usd`. The conversation's total was $0.0161, and the agent charged the
  growth ($0.0108): $0.0008, about 8%, past the budget. The loop went on with new
  sessions (so a fresh session took over after a reply step), and the goal completed with
  $0.0492 of a $0.05 cap spent. The step cap was reached in the same step, and `decide`
  gave done, which comes before a cap.
- **The budget of a resumed session** counted only what it spent after the resume, not
  the earlier conversation: in another run a resumed session ended with a conversation
  total above its $0.02 budget, with no budget hit.
- **The stall limit.** With a $0.02 budget per step, every session ended by itself under
  its budget, but no phase was accepted three steps in a row, and the run ended stuck
  (exit 4) with $0.07 spent.

Still not seen: everything left in the two "Needs a paid probe" lists, and a plugin or
hook that fails to load (other than the "Not logged in" case), a long goal with many
sessions, other models, the tripwire catching a forged reply, a notify command that
hangs, and a run on Linux.

## `goals run`, both ways

```mermaid
flowchart LR
    run["goals run<br/>cli.py run"]
    plan["mode_a.build_mode_a_plan"]
    text["Prints the next instruction<br/>for you or the agent to paste"]
    command["run_command.py<br/>--unattended, --resume, --stop, --status"]
    loop["run_loop.py<br/>the loop"]
    agent["run_claude.py<br/>the Claude Code agent"]
    starter["runner/claude.py<br/>used by the bench and run_claude.py"]
    env["GOALS_IN_RUN and GOALS_UNATTENDED on every step;<br/>GOALS_RUNNER_STEP on all but a reply step"]
    hook["Reply hook records nothing<br/>while GOALS_RUNNER_STEP is set"]
    gate["GOALS_UNATTENDED proof rules"]
    codex["PLANNED: a Codex agent"]
    run --> plan --> text
    run --> command --> loop
    command --> agent --> starter
    loop --> env --> hook
    env --> gate
    command -.-> codex
```

The dashed arrow is planned. The Stop gate (`GOALS_ENFORCE`) is not set on a step.

## Tests

- `tests/test_runner_claude.py` tests the session starter with stand-in
  programs: the bench's command byte for byte, the new flags, a stop request
  (SIGINT first, SIGTERM for a session deaf to it), the pid file, and stopping a
  session left running by a runner killed hard.
- `tests/test_run_claude.py` tests the Claude Code agent: the session it starts,
  a reply step that resumes one and a table of what it is charged,
  the budget rounding, the steps it refuses, a table of how a session's end becomes
  a step's outcome, and four runs of the real loop with stand-in `claude` scripts
  (a stop asked for mid-step, a missing plugin, and a loop killed hard, then
  started again under the same run id and under another).
- `tests/test_run_decision_core.py` tests the ledger and the decision rules
  with no process and no model; its only files are ledgers in a temp folder.
- `tests/test_run_goal_state.py` tests the goal reader on real goals in temp
  folders, the hooks called as plain functions, and checks that a read changes no
  file; also a table of questions asked, answered and closed, and where a reply goes. `tests/test_run_lock.py` and `tests/test_run_stop.py` test the lock and
  the stop file; a few lock tests start small Python processes that take the lock,
  never an agent.
- `tests/test_run_loop.py` tests the loop on real goals in temp folders, driven by
  a scripted fake agent that may call the engine (record a decision, ask you, fail
  a review, accept a phase). It covers each cap, each kind of end and starting
  again after it, the failures that end a run with exit 5, a goal log damaged five
  ways, a lock removed or taken mid-step, Ctrl-C, crashes at three points in a step,
  and one run in a child process that is killed mid-step and then resumed; and your
  reply: where it goes, each state that refuses it, a reply step cut off, an answered
  question closed by the next step, and `waiting.md`. No model and no agent process.
- `tests/test_run_command.py` tests the command on real goals in temp git repositories:
  the approved defaults and each option, the refusals before anything is made, the
  environment and tool lists, the plugin folder, the secrets pre-flight, that it sets
  `GOALS_UNATTENDED` and passes `cleanup` and `recover`, `--stop`, `--status` and
  `--resume` against ledgers made by real runs, signals (in a child process too), the
  old `goals run`, full runs to done and to a cap with a stand-in agent, runs through the
  Claude Code agent with stand-in `claude` scripts (one asks, then takes a `--reply` by
  `--resume` and is charged the growth), `--reply` and its refusals, `waiting.md`, and
  `--notify-cmd` (its environment, every exit, a failing, missing and slow command, and
  that it is never saved).
- `tests/test_unattended_runs_doc.py` reads the user guide's text and checks its facts
  against the code: each default limit with its unit (`DEFAULT_LIMITS`), each exit code
  with the meaning the report prints (`EXIT_MEANINGS`), the notify time limit in seconds
  (`NOTIFY_SECONDS`), the stall counts (by calling `count_progress`), the worked examples
  (by calling `step_shares` and `new_caps`), that the always-refused list is exactly the
  code's refused commands and no command sits on the wrong list, which variables pass and
  which do not, the secret file names, and the options of `goals run`. It cannot tell
  whether the sentences around those facts are still right.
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
| Claude Code agent | `src/goals/run_claude.py` | `claude_agent`, `step_outcome`, `resumed_outcome`, `stop_leftover_sessions`, `stop_leftover_session`, `_check_pid_file` |
| Run ledger | `src/goals/runner/ledger.py` | `Caps`, `Ledger`, `start_step`, `charge_interrupted`, `session_spend`, `save_ledger` |
| Decision core | `src/goals/runner/decide.py` | `decide`, `after_step` (`close_with_outcome`, `count_progress`), `Decision` |
| Goal reader | `src/goals/run_state.py` | `find_goal`, `read_run_state`, `answered_questions`, `reply_route`, `event_offset`, `step_state` |
| Run lock | `src/goals/runner/lock.py` | `acquire_lock`, `hold_lock`, `release_lock` |
| Stop file | `src/goals/runner/stop.py` | `request_stop`, `stop_requested`, `clear_stop` |
| Run loop | `src/goals/run_loop.py` | `run_loop`, `StepRequest`, `RunResult`, `check_reply`, `REPLY_NOTE`, `IN_RUN_ENV` |
| `goals run` | `src/goals/cli.py`, `src/goals/mode_a.py` | `run`, `build_mode_a_plan` |
| The command | `src/goals/run_command.py` | `start_run`, `stop_or_status`, `waiting_text`, `run_notify`, `NOTIFY_SECONDS`, `DEFAULT_LIMITS`, `ALLOWED_TOOLS`, `DENIED_TOOLS`, `EVENT_STORE_FILES`, `CLAUDE_LOGIN_ENV`, `untracked_secrets`, `signals_as_ctrl_c` |
| Reply-hook seam | `src/goals/agent_hooks.py` | `RUNNER_STEP_ENV`, `record_user_prompt` |
| Unattended seam | `src/goals/gates.py` | `unattended_run` |
