# Module map: what is in `src/goals/`

[Back to the overview](../architecture.md)

`src/goals/` holds about 60 Python modules. This page sorts them into six
layers, so you know where to look first, and shows which layer imports which.

## How to read this

- A box is a **layer**: a group of modules with the same kind of job.
- An arrow `A --> B` means "at least one module in A imports a module in B". It
  points from the code that uses something to the code being used.
- A **dashed** arrow means every import behind it sits inside a function, so it
  only runs when that function is called. Goals does this to avoid an import
  loop at start-up.
- Imports between modules of the same layer are not drawn.

The arrows are not drawn by hand from memory. `tests/test_architecture_docs.py`
reads the table at the bottom of this page and the arrows in the diagram, finds
each module's real imports with Python's `ast` module, and fails if they
disagree. So when you add a module, or an import that crosses two layers, that
test tells you what to change here.

## Layer diagram

```mermaid
flowchart TB
    %% drift-test: layer arrows
    entry["Entry points<br/>the goals CLI, the plugin hooks, setup"]
    workflows["Workflows<br/>one function per user-facing command"]
    views["Views and reports<br/>dashboard, HANDOFF.md, .goals export, brief, issues"]
    features["Feature modules<br/>loops, skills, memory, policy, sources"]
    core["Core<br/>data models, event store, gates, git"]
    runner["Session runner<br/>session starter, run ledger, decision core, lock, stop file"]
    entry --> workflows
    entry --> views
    entry --> features
    entry --> core
    workflows --> views
    workflows --> features
    workflows --> core
    views --> workflows
    views --> features
    views --> core
    views --> runner
    features --> views
    features --> core
    core -.-> views
    core --> runner
```

### What the arrows tell you

- **Most arrows point down to Core.** `models.py` sits at the very bottom: it
  imports no other Goals module. Almost every write goes through
  `runtime.append_event` into `storage.py` (the event log); the reply hook is
  the exception and calls `EventStore.append` directly.
- **Core reaches up only lazily.** `runtime.append_event` (in
  `src/goals/runtime.py`) refreshes the `.goals/` export, `DISCOVERY.md` and
  `HANDOFF.md` after each event. It imports `projections.py`,
  `discovery_notes.py` and `handoff.py` inside functions, which is why that
  arrow is dashed.
- **Views and features use each other.** For example the dashboard asks
  `capabilities.py` for gaps, and `loop_builder.py` writes a `GOAL.md` through
  `portability.py`.
- **Views read helpers from one workflow module.** `dashboard.py`,
  `discovery_notes.py` and `issues.py` import read-only helpers from
  `checkpoint_workflows.py`.
- **Core uses one runner module, the lock.** `runtime.py` takes it so that only
  one rerun of a goal's recorded checks happens at a time.
- **The runner's own modules stand alone.** Every module in `runner/` (the
  session starter, ledger, decision core, lock and stop file) imports nothing from
  the rest of Goals; `decide.py` imports only the ledger beside it. Four modules in
  the views layer join them to the engine, and they are the `views --> runner`
  arrow. The goal reader, `run_state.py`, reads the goal through the engine and
  imports the decision core's types. The loop, `run_loop.py`, uses the reader, the
  workspace check in `runtime.py`, and the ledger, decision core, lock and stop
  file. The Claude Code agent, `run_claude.py`, uses the loop's request type, the
  reader's state names and the session starter. The command, `run_command.py`, reads the
  ledger, lock and stop file for `goals run --status` and `--stop`, uses the session
  starter's group stop for the `--notify-cmd` command, and is the only caller of the loop
  and the agent; `cli.py` calls it. Nothing else in `src/goals/` imports
  `runner/`. See [runner and bench](runner-and-bench.md).

## Layers in one line each

| Layer | Job | Start reading at |
|---|---|---|
| Entry points | Turn a command line or a hook call into a function call, and print the result | `cli.py`, then `agent_hooks.py` |
| Workflows | One function per user-facing command, such as `start_workflow` or `accept_phase` | `workflows.py`, `phase_workflows.py` |
| Views and reports | Read the goal's state and write or print something for a person or an agent | `projections.py`, `mode_a.py`, `brief.py` |
| Feature modules | Self-contained topics: loop designs, skills and capabilities, memory, permissions, sources, merge risk | the module named after the topic |
| Core | The data shapes, the append-only event log, the review gate, phase transitions, git | `models.py`, `storage.py`, `runtime.py`, `gates.py` |
| Session runner | Start one headless agent session, stop it on request or from a pid file it left, and report how it ended; keep an unattended run's ledger, decide its next move, and hold its lock and stop file | `runner/claude.py`, `runner/decide.py` |

## Every module

The `layer` column is what the drift test reads. Keep one row per module, the
module name in backticks, and the layer as one lowercase word that matches a box
id in the diagram above (`entry`, `workflows`, `views`, `features`, `core`,
`runner`).

| Module | layer | Area | What it does |
|---|---|---|---|
| `cli.py` | entry | command line | The `goals` command (Typer). Each command reads its flags, calls a workflow or core function, and prints the result. |
| `agent_hooks.py` | entry | plugin hooks | Backends for the three hooks: the SessionStart context, the opt-in Stop gate, and recording the user's typed replies. |
| `setup.py` | entry | install | `goals setup`: adds the plugin to Claude Code's settings and copies the bundled skills for Claude Code or Codex. |
| `workflows.py` | workflows | simple commands | `goals start`, `goals next`, `goals check`, `goals view` and `goals finish`, and the text each prints. |
| `phase_workflows.py` | workflows | phase steps | Start a phase, record evidence, verify, review, accept; adds the memory digest when the last phase is accepted. |
| `checkpoint_workflows.py` | workflows | checkpoints | Record, waive and list checkpoints. Decides which recorded user reply may close a checkpoint that is the user's to answer. |
| `reply_transcript.py` | core | checkpoints | Looks for a recorded reply in the transcript Claude Code writes, so a reply piped into the hook closes nothing. |
| `decision_workflows.py` | workflows | decisions | Record a decision (a user's own choice is also logged to private memory), explain one, build the decision brief. |
| `source_workflows.py` | workflows | sources | Record a source and its claims, list sources, check their freshness. |
| `skill_workflows.py` | workflows | skills | The `goals skills` subcommands: list, install, preflight, import. |
| `tool_workflows.py` | workflows | tools | `goals tools doctor`. |
| `simulate.py` | workflows | self-check | `goals simulate`: four scripted scenarios run in throwaway folders. |
| `projections.py` | views | derived files | Writes the derived files: the `.goals/` export, the goal's `architecture.md`, and `dashboard.html`. |
| `portability.py` | views | portable spec | `.goals/GOAL.md` and `.goals/goal-state.json`, the managed block in `AGENTS.md` and `CLAUDE.md`, and the native `/goal` stop condition. |
| `handoff.py` | views | handoff | `goals note`, `HANDOFF.md`, and the "Where we left off" section of `goals next` (with commits made since the last record). |
| `discovery_notes.py` | views | discovery | `DISCOVERY.md`, rebuilt from the goal's Discovery records. |
| `dashboard.py` | views | dashboard | Renders the HTML dashboard. |
| `architecture.py` | views | goal map | The goal's own architecture map (built, planned, blocked, deferred) and `goals architecture check`. |
| `diagram.py` | views | diagrams | Mermaid or Excalidraw output for `goals diagram`. |
| `mode_a.py` | views | agent handoff | Builds the prompt that `goals next` prints, with the evidence template and recommended checks. |
| `brief.py` | views | brief | The plain-language brief: who the goal waits on, what needs the user, what the agent can do next. |
| `health.py` | views | health | Runs the read-only analyses once (issues, merge, architecture, capabilities, sources, registries) for `goals check` and the dashboard. |
| `issues.py` | views | issues | Collects what blocks the goal: missing proof, open questions, capability gaps, merge risk. |
| `proof_summary.py` | views | proof line | The one `Checks:` line: how many checks the engine ran, how many were by hand, how many waived. |
| `rubric.py` | views | gate words | Maps the gate's typed facts to the words people see (gap, bug, verification miss). |
| `audit.py` | views | audit | `goals validate` and `goals lineage`: replays the log and walks the cause links between events. |
| `journey.py` | views | journey | The building journey: assumptions and breakdowns as plain text. |
| `run_state.py` | views | runner | Reads a goal for an unattended run: finds the goal to run (refusing when it is not clear which), builds the decision core's `RunState` from one read of its log (failed reviews by the engine's own rule; a question the person answered that the agent has not closed reads as the agent's turn), says where the person's reply goes (`reply_route`), lists the replies the log holds for the loop's tripwire (`recorded_replies`) and what is still asked of the person (`open_questions`, `other_asks`), and maps the session starter's end states to the decision core's. Writes nothing to the goal or `GOALS_HOME`. |
| `run_loop.py` | views | runner | The unattended run's loop: holds the goal's lock, keeps the run's ledger in the goal's `runs/` folder, and starts agent steps one after another (the agent is passed in) until the decision core says stop; every expected failure ends it with exit 5 and a reason. Each step's request carries a stop check; a `cleanup` hook sees the goal's `runs/` folder before any ledger is read, and a `recover` hook a step a crash left open. Sends the person's reply as a step of its own, only while the goal waits on them, stops the run when a step leaves a reply it did not deliver (the tripwire), and leaves `waiting.md` when a run ends waiting on them. Only `run_command.py` calls it. |
| `run_claude.py` | views | runner | The Claude Code agent for the loop: one headless session per step through `runner/claude.py`, with every policy (model, tools, environment, folders) passed in. Refuses a step with no budget or clock, maps how the session ended to the step's outcome (cost, tokens, `plugin_missing`, `hooks_missing`, `stopped`), resumes the session that asked for a reply step and charges only what its totals grew by, and stops sessions any dead run of the goal left running. Only `run_command.py` calls it. |
| `run_command.py` | views | runner | `goals run --unattended`, `--resume`, `--reply`, `--stop` and `--status`, `waiting.md`'s text and the `--notify-cmd` command: the approved default limits (`DEFAULT_LIMITS`), the tools and environment a session gets (edits of the event store and `runs/` denied, no `goals run` inside a step), the plugin folder, the secrets pre-flight, creating the goal for an objective, signals, and the report. Runs the loop with the Claude Code agent. |
| `metrics.py` | views | metrics | `goals metrics`: read-only counts across this repo's past goals. |
| `decisions.py` | features | decisions | The rule for when a decision must go to the user (`should_surface_decision`), plus the decision brief and explanations. |
| `permission_policy.py` | features | permissions | Matches a tool or action against `registries/permissions.yml` and answers allow, agent_decide, ask_user or deny. |
| `registry.py` | features | registries | Checks the shape of every file in `registries/`. |
| `user_memory.py` | features | private memory | `preferences.md` and `observations.md` under `~/.goals/user/`; turns confirmed preferences into ask-or-act signals. |
| `memory.py` | features | project memory | Friction notes and suggestions in `.agent-workflow/self-evolution/memory.json`. |
| `sources.py` | features | sources | Source and claim summaries, and the freshness check. |
| `merge_readiness.py` | features | merge risk | Dirty worktrees, branch drift, overlapping files and migration order across sibling worktrees. |
| `loop_builder.py` | features | loops | The loop design (`loop-design.json`), the visual builder and its HTML preview, and turning a design into phases. |
| `loop_catalog.py` | features | loops | Imports a loop from a URL, file, folder or catalog. |
| `loop_check.py` | features | loops | Lints a loop design and can apply the safe fixes. |
| `loop_improve.py` | features | loops | Regression detection after a phase, and the opt-in improvement plan. |
| `validation_profiles.py` | features | loops | Reusable proof rules from `registries/profiles.yml`. |
| `capabilities.py` | features | capabilities | Compares what the goal needs (browser, skill, tool, service) with what is installed. |
| `skill_discovery.py` | features | skills | Finds `SKILL.md` files in the agents' skill folders and the bundled skills; installs bundled skills. |
| `skill_capabilities.py` | features | skills | The skill capability report, and quarantining a skill. |
| `phase_skills.py` | features | skills | `PHASE_SKILLS`, the one table of which bundled skill each standard phase loads, and how to name it for Claude Code or Codex. |
| `adapter_inventory.py` | features | agent tools | Detects the Claude Code and Codex command-line tools and builds a tool-health report. |
| `adapters.py` | features | agent tools | `goals adapter check`, and a helper that builds the native prompt. |
| `tools.py` | features | tool health | The tool-health report; can record it as an event. |
| `models.py` | core | data shapes | Every data shape (Pydantic): events, the goal snapshot, phases, evidence, gate results, decisions, memory records. Unknown keys are rejected. |
| `storage.py` | core | event log | `EventStore`: the append-only `events.jsonl` under a file lock, replay into a snapshot (`derive_snapshot`), atomic file writes. |
| `runtime.py` | core | engine | Creating a goal and choosing its folder, finding the active goal, `append_event`, phase transitions, `run_check` (the one way a command is run), `verify_phase` (runs the checks) and `run_gate` (runs the goal's preconditions first), with `failed_review_count`, the one rule for counting a phase's failed reviews. |
| `gates.py` | core | review gate | Passes a phase only on executed, passing checks; holds the goal-level rules (decision, budget, preconditions, stale proof) and the `GOALS_UNATTENDED` rules. |
| `proof_inputs.py` | core | stale proof | Hashes the files a check reads, says when a passing check no longer matches them, and which commands read the goal's own state. |
| `criteria.py` | core | criteria | Criterion ids such as `P3.C1`. |
| `empty_checks.py` | core | empty checks | Says whether a check command always succeeds (`true`, `echo ok`, `cmd \|\| true`), so a pass proves nothing. Pure text rule: no model, no file, nothing stored. |
| `checkpoints.py` | core | checkpoint rules | Which checkpoints block a phase, which wait on the user, which replies came after a question, and the words the reply hook records for a prompt (`reply_as_recorded`). |
| `git_ops.py` | core | git | Repo root, branches, worktrees, clean-tree checks, slugs, and the one-call `cd` and `git -C` forms goals prints. |
| `token_budget.py` | core | token budget | Sums the token usage in a Claude Code transcript, for the Stop gate. |
| `schemas/core.py` | core | schema re-exports | Re-exports the core types from `models.py` (events, snapshot, phases). |
| `schemas/architecture.py` | core | schema re-exports | Re-exports the architecture-map types from `models.py`. |
| `schemas/capabilities.py` | core | schema re-exports | Re-exports the capability types from `models.py`. |
| `schemas/decisions.py` | core | schema re-exports | Re-exports the decision types from `models.py`. |
| `schemas/gates.py` | core | schema re-exports | Re-exports the gate types from `models.py`. |
| `schemas/memory.py` | core | schema re-exports | Re-exports the memory types from `models.py`. |
| `schemas/merge.py` | core | schema re-exports | Re-exports the merge-readiness types from `models.py`. |
| `schemas/permissions.py` | core | schema re-exports | Re-exports the permission types from `models.py`. |
| `schemas/sources.py` | core | schema re-exports | Re-exports the source types from `models.py`. |
| `schemas/workflows.py` | core | schema re-exports | Re-exports workflow result types from `models.py`. |
| `runner/claude.py` | runner | session runner | Starts one headless Claude Code session (`claude -p`) with a clock and a budget, and reports how it ended (cost, tokens, plugins, hook outcomes). For an unattended run it can also stop a session on request (SIGINT first), write a pid file (naming a resumed session by the id it resumes), and stop a session a dead run left running. |
| `runner/ledger.py` | runner | runner | An unattended run's caps and saved ledger (spend, time, steps, stalls, one record per step), written atomically; charges a step cut off by a crash its whole allotment, and sums what a session was charged (`session_spend`) for a step that resumes it. |
| `runner/decide.py` | runner | runner | The pure rule for an unattended run's next move (continue, done, needs you, cap hit, stuck, tool error, stopped), with exit codes (and exit 1 for a reply the loop refuses), and the ledger update after each step. |
| `runner/lock.py` | runner | runner | One lock per goal (`runner.lock`: pid, host, start time), taken with an exclusive create, so two unattended runs never work one goal at once; a dead owner's lock is taken over under a guard file. |
| `runner/stop.py` | runner | runner | The stop file: a person leaves `STOP` in the run's folder to ask an unattended run to stop; only whether it exists counts. |

The `schemas/` modules are narrower import paths onto `models.py`. Today only
the tests import them; the code imports `goals.models` directly.
