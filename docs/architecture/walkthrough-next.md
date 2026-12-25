# Walkthrough: what happens when you type `/goals:next`

[Back to the overview](../architecture.md)

This page follows one real path through the code, file by file: you type
`/goals:next` in Claude Code while a goal is in phase P3 (Execute), and the
agent works the phase through to accepted.

## How to read this

- Two sequence diagrams: first how the handoff prompt is built, then what the
  agent does with it. Time runs downward.
- Each step below the diagrams names the file and function that runs, so you
  can open the code next to this page.
- The commands in the second diagram are run by the agent in its shell, because
  `commands/next.md` tells it to. Goals itself never runs the agent.

## Part 1: from `/goals:next` to the handoff prompt

```mermaid
sequenceDiagram
    participant You
    participant CC as Claude Code
    participant Hook as goals hooks user-prompt
    participant Agent
    participant CLI as cli.next_command
    participant WF as workflows.next_workflow
    participant Files as goal folder
    You->>CC: /goals:next
    CC->>Hook: UserPromptSubmit
    Hook-->>CC: records nothing, a slash command is not a reply
    CC->>Agent: the text of commands/next.md
    Agent->>CLI: goals next --agent claude
    CLI->>WF: next_workflow(cwd, agent=claude)
    WF->>Files: claim_worktree checks the folder and branch
    WF->>Files: emit_dashboard writes architecture.md and dashboard.html
    WF->>Files: load_active_snapshot replays events.jsonl
    WF->>Files: left_off_lines reads the latest note and runs git rev-list
    WF->>WF: build_mode_a_plan builds the prompt
    CLI-->>Agent: the handoff prompt on stdout
```

Step by step:

1. **You type `/goals:next`.** Claude Code fires the UserPromptSubmit hook
   (`hooks/hooks.json`, then `scripts/plugin-bootstrap.sh`, then
   `goals hooks user-prompt`). `record_user_prompt` in
   `src/goals/agent_hooks.py` sees a leading `/` and records nothing: a slash
   command is a command, not an answer to a question.
2. **The command text reaches the agent.** Claude Code replaces `/goals:next`
   with the body of `commands/next.md`: run `goals next`, assess, build, prove,
   review, accept, check, leave a note.
3. **The agent runs `goals next --agent claude`.** Typer calls
   `next_command` in `src/goals/cli.py`, which calls `next_workflow` in
   `src/goals/workflows.py`.
4. **`claim_worktree`** (`src/goals/runtime.py`) finds the goal folder
   (`active_goal_dir` looks for `.agent-workflow/goals/*/` in this checkout),
   checks the folder still exists, and checks that git is on the goal's branch.
   If you ran it from the base checkout, the error names the worktree and prints
   the one-call form to run there, `cd <worktree> && goals <command>`.
5. **`emit_dashboard`** (`src/goals/projections.py`) replays the log, writes the
   goal's own `architecture.md`, runs the read-only health checks
   (`build_goal_health` in `src/goals/health.py`: capabilities, architecture
   check, merge readiness, sources, issues, brief, registries) and writes
   `dashboard.html` (`render_dashboard` in `src/goals/dashboard.py`).
6. **`load_active_snapshot`** replays `events.jsonl` into the current state
   (`EventStore.snapshot` and `derive_snapshot` in `src/goals/storage.py`).
7. **`left_off_lines`** (`src/goals/handoff.py`) adds "Where we left off": the
   latest `goals note`, then the commits made in the goal's folder since the
   commit saved in `handoff-head.json`, listed with
   `git rev-list --first-parent`. It never raises; on any failure the section
   is left out.
8. **`build_mode_a_plan`** (`src/goals/mode_a.py`) checks that the `claude`
   command answers (`check_adapter` in `src/goals/adapter_inventory.py`), picks
   the current phase, lists recommended checks (it adds `uv run pytest -q` when
   the project has a `pyproject.toml` and uses pytest or a `tests/` folder), loads project
   memory suggestions, builds the evidence template with one `auto` check
   covering `P3.C1`, names the phase's skill (`skills_for_phase` in
   `src/goals/phase_skills.py`), and renders the short prompt. `goals next --full` gives the
   long version with the permission, source, memory and portability steps.
9. **The CLI prints the prompt.** The agent now knows the phase, the skill to
   load (`goals:goals-build` in P3), its
   acceptance criteria with ids (`P3.C1`, `P3.C2`, ...), the evidence file to
   write, and the next six steps.

## Part 2: the agent works the phase

```mermaid
sequenceDiagram
    participant Agent
    participant CLI as goals CLI
    participant RT as runtime
    participant Log as events.jsonl
    participant Derived as goal.json, .goals, HANDOFF.md
    participant Stop as Stop hook
    Agent->>CLI: goals assess assume ... --phase P3 --depends
    CLI->>RT: append_event assumption_recorded
    RT->>Log: append under the lock
    RT->>Derived: rebuild
    Agent->>Agent: edit code, following the goals-build skill
    Agent->>CLI: goals phase evidence P3 --file evidence-p3.json
    CLI->>Log: phase_evidence
    Agent->>CLI: goals phase verify P3
    RT->>RT: run each auto check in the worktree
    CLI->>Log: phase_verified
    Agent->>CLI: goals phase review P3
    CLI->>Log: phase_reviewed PASS
    Agent->>CLI: goals phase accept P3
    CLI->>Log: phase_accepted, current phase becomes P4
    Agent->>CLI: goals check
    CLI-->>Agent: Waiting on the agent, next step
    Agent->>CLI: goals note --stopped ... --next ...
    CLI->>Log: session_note_recorded
    Agent->>Stop: tries to end the turn
    alt GOALS_ENFORCE set and P4 has agent work
        Stop-->>Agent: block, keep going on P4
    else otherwise
        Stop-->>Agent: stop allowed
    end
```

Step by step:

1. **Assess.** `goals assess assume "I'm assuming X" --phase P3 --depends`
   (with `--building` and `--toward`) writes `assumption_recorded`;
   `goals assess breakdown` writes `breakdown_recorded`. Both go through `append_event` in
   `src/goals/runtime.py`, which appends under the lock and rebuilds `goal.json`,
   `.goals/`, `DISCOVERY.md` (when Discovery records exist) and `HANDOFF.md`. An
   assumption with `--depends` now needs its own automated check in P3.
2. **Build.** The agent edits code. `commands/next.md` points it at the
   `goals-build` skill for P3, and `goals-test` for writing checks that can fail.
3. **Evidence.** The agent writes `evidence-p3.json` and runs
   `goals phase evidence P3 --file evidence-p3.json`. `phase_evidence` in
   `src/goals/cli.py` parses it as `Evidence` (unknown keys rejected) and
   `record_phase_evidence` in `src/goals/phase_workflows.py` writes
   `phase_evidence`.
4. **Verify.** `goals phase verify P3` runs `verify_phase` in
   `src/goals/runtime.py`: each `auto` command runs in the worktree and the real
   exit code is written in `phase_verified`. If one fails, the agent fixes the
   code and verifies again.
5. **Review.** `goals phase review P3` runs `run_gate`, then `review_phase` in
   `src/goals/gates.py`, and writes `phase_reviewed`. On `FAIL` the agent fixes
   and repeats steps 3 to 5; on `BLOCKED` the command text tells it to stop and
   ask you. See [proof](proof.md).
6. **Accept.** `goals phase accept P3` runs `transition_phase` in
   `src/goals/runtime.py`, which re-checks the accept rules and writes
   `phase_accepted`. On replay the current phase becomes P4.
7. **Check.** `goals check` runs `check_workflow` in `src/goals/workflows.py`:
   the same health checks as step 5 of part 1, the dashboard, and a "Waiting on"
   line from `build_goal_brief` in `src/goals/brief.py`. If it says you are
   needed, the agent asks one question and stops.
8. **Note.** Before stopping, `goals note --stopped ... --next ...` writes
   `session_note_recorded` (`record_session_note` in `src/goals/handoff.py`), so
   the next session's SessionStart block and `goals next` show it.
9. **Stop.** When the agent tries to end its turn, the Stop hook runs. With
   `GOALS_ENFORCE` unset it always allows the stop. With it set, P4 now has work
   for the agent, so it blocks, unless the goal waits on you, your token ceiling
   is reached, or the review breaker has tripped. See [hooks](hooks.md).

## Files touched, in one table

| File | Written by | In this walkthrough |
|---|---|---|
| `.agent-workflow/goals/<id>/events.jsonl` | `EventStore.append` | one line per assess, evidence, verify, review, accept and note |
| `.agent-workflow/goals/<id>/goal.json` | `EventStore.append` | after every event |
| `.agent-workflow/goals/<id>/HANDOFF.md` | `refresh_handoff` | after every event |
| `.agent-workflow/goals/<id>/handoff-head.json` | `_record_head` in `src/goals/handoff.py` | after every event except a note or a reply |
| `.agent-workflow/goals/<id>/dashboard.html`, `architecture.md` | `emit_dashboard_for_snapshot` | on `goals next` and `goals check` |
| `.agent-workflow/goals/<id>/evidence-p3.json` | the agent | before `goals phase evidence` |
| `.goals/GOAL.md`, `.goals/goal-state.json` | `export_snapshot` | after every event |
| your project's source files | the agent | during Build |
