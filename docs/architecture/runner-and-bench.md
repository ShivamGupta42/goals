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
| `src/goals/runner/claude.py` | **BUILT** | Starts one headless Claude Code session and reports how it ended. Nothing in `src/goals/` calls it; only the bench does. |
| `bench/run.py`, `bench/report.py` | **BUILT** | Runs 10 small test goals on a cheap model and judges each with its own check. Run by hand, never in CI. |
| `src/goals/runner/ledger.py`, `src/goals/runner/decide.py` | **BUILT, nothing calls it yet** | The decision core of the planned autopilot: a run's caps and ledger, and the rule for its next move. See [Decision core](#decision-core). |
| `goals run` | **BUILT, small** | Prints the next instruction for the agent (`build_mode_a_plan` in `src/goals/mode_a.py`). It does not start or control any agent process. |
| Unattended autopilot under the `goals run` name | **PLANNED, not built** | A runner that would drive agent sessions through a goal on its own. The code comment on `RUNNER_STEP_ENV` in `src/goals/agent_hooks.py` and the "Mode B standalone runner" section of `ROADMAP.md` describe it. |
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
| Request | `SessionRequest` | prompt, folder, model, plugin folder, allowed tools, budget, clock, log path, optional resume id and system-prompt note |
| Command | `build_command` | `claude -p` with stream-json output and hook events included |
| Run | `run_session` | starts it in a new process group, waits for the clock, writes stdout to the log |
| Stop | `stop_group` | sends SIGTERM, then SIGKILL, to the whole group |
| Read the end | `session_ending` | session id, cost, models used, budget hit, error |
| Outcome | `State` | `finished`, `budget_hit`, `timed_out`, `error`, `didnt_start` |

## Decision core

The first piece of the planned autopilot is plain code with no model, no clock
and no agent process. `src/goals/runner/ledger.py` holds a run's caps (money,
tokens, active hours, minutes per step, steps, failed reviews per phase, a stall
count; no defaults, at least a money or a token cap is required, and an
active-hours cap needs minutes per step too) and its
ledger: spend, active time, step and stall counts, failed reviews per phase,
session ids, and one record per step. A step is recorded as started before its
session runs, so after a crash the step with no result is charged its whole
allotment. The ledger is saved as sorted JSON through a temp file and a rename.
`src/goals/runner/decide.py` turns the ledger and the goal's state into one
decision with an exit code: `0` done, `2` needs you, `3` a cap hit, `4` stuck,
`5` an agent or tool error, `130` stopped by you, or continue. Its docstring
gives the order the rules are checked in.

Not built yet: the loop that starts sessions, any command-line option, reading
the goal's real state, the lock, the stop file, and delivering your reply to
the session that asked. Nothing in `src/goals/` calls the decision core today.

## Today's `goals run` and the planned autopilot

```mermaid
flowchart LR
    today["goals run<br/>cli.py run"]
    plan["mode_a.build_mode_a_plan"]
    text["Prints the next instruction<br/>for you or the agent to paste"]
    auto["PLANNED: unattended autopilot"]
    starter["runner/claude.py<br/>BUILT, bench only"]
    env["PLANNED: sets GOALS_RUNNER_STEP<br/>on the sessions it starts"]
    hook["Reply hook records nothing<br/>while it is set, BUILT"]
    gate["GOALS_UNATTENDED proof rules<br/>BUILT"]
    stop["GOALS_ENFORCE Stop gate and caps<br/>BUILT"]
    today --> plan --> text
    auto -.-> starter
    auto -.-> env -.-> hook
    auto -.-> gate
    auto -.-> stop
```

The dashed arrows are planned connections. Today nothing sets
`GOALS_RUNNER_STEP`, and nothing in `src/goals/` imports `runner/claude.py`.

## Tests

- `tests/test_runner_claude.py` tests the session starter with stand-in
  programs.
- `tests/test_run_decision_core.py` tests the ledger and the decision rules
  with no process and no model; its only files are ledgers in a temp folder.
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
| Session starter | `src/goals/runner/claude.py` | `run_session`, `build_command`, `session_ending` |
| Run ledger | `src/goals/runner/ledger.py` | `Caps`, `Ledger`, `start_step`, `charge_interrupted`, `save_ledger` |
| Decision core | `src/goals/runner/decide.py` | `decide`, `after_step`, `Decision` |
| `goals run` today | `src/goals/cli.py`, `src/goals/mode_a.py` | `run`, `build_mode_a_plan` |
| Reply-hook seam | `src/goals/agent_hooks.py` | `RUNNER_STEP_ENV`, `record_user_prompt` |
| Unattended seam | `src/goals/gates.py` | `unattended_run` |
