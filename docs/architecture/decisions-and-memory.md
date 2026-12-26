# Decisions, permissions and memory

[Back to the overview](../architecture.md)

Three pieces decide when the agent should stop and ask you:

1. **The decision rule** says whether a decision is yours to make or can stay
   with the agent.
2. **The permission policy** says whether a tool or action is fine, needs you,
   or should not be used.
3. **Your private memory** holds preferences you confirmed. They can make Goals
   ask you *more* often, never less.

None of them can stop the agent from calling a tool. They are advice the agent
asks for (the `goals next --full` prompt tells it to) and records it can be held
to. The hard stops are the review gate and the user checkpoints described in
[goal lifecycle](goal-lifecycle.md).

## How to read this

- The flowcharts are read top to bottom; each diamond is one test, and the first
  test that says "ask you" wins.
- "Floor" means a rule your preferences cannot turn off.

## 1. Does a decision need you?

`should_surface_decision` in `src/goals/decisions.py`:

```mermaid
flowchart TB
    d["A decision with options"]
    b{"priority is blocking?"}
    h{"any option high risk?"}
    m{"any option medium risk<br/>and not reversible?"}
    pi{"your preference: confirm<br/>anything you can't undo,<br/>and an option is not reversible?"}
    pr{"your preference: confirm risky,<br/>and an option is not low risk?"}
    ask["Ask you"]
    agent["Agent decides,<br/>records the assumption"]
    d --> b
    b -->|"yes"| ask
    b -->|"no"| h
    h -->|"yes"| ask
    h -->|"no"| m
    m -->|"yes"| ask
    m -->|"no"| pi
    pi -->|"yes"| ask
    pi -->|"no"| pr
    pr -->|"yes"| ask
    pr -->|"no"| agent
```

- The first three tests are the floor. Your preferences are only read after
  them, and can only add reasons to ask.
- Where it is used: `goals decision explain --file decision.json` (with your
  preferences) for one decision, and the decision brief (`goals decision brief`
  with your preferences, `goals brief` without) for decisions stored on the
  goal. Stored decisions come only from `decision_requested` events, which no
  current command writes, so in practice the questions you see come from
  checkpoints and from `goals issues`.
- `goals decision record "question" --choice "..." --by user` (or `--by agent`)
  logs a decision that was made. It writes `decision_recorded` to the goal's
  log, and a choice made by you is also logged in your private memory (below).

## 2. Can the agent use this tool?

`goals permission check NAME --kind plugin --action "..."` calls
`decide_permission` in `src/goals/permission_policy.py`:

```mermaid
flowchart TB
    req["Tool name, kind, action, reason"]
    load["Load registries/permissions.yml"]
    match{"any policy's match words<br/>in the request?"}
    best["Pick the strictest match:<br/>deny, then ask_user, then agent_decide"]
    flag{"--requires-user-approval?"}
    ask["ask_user"]
    agent["agent_decide"]
    out["Answer with decision, risk,<br/>question for you, next action"]
    req --> load --> match
    match -->|"yes"| best --> out
    match -->|"no"| flag
    flag -->|"yes"| ask --> out
    flag -->|"no"| agent --> out
```

The policies in this repo's `registries/permissions.yml`:

| Policy | Match words (sample) | Decision |
|---|---|---|
| `repo-local-safe` | local, tests, docs, dashboard | `agent_decide` |
| `external-service` | github, remote, connector, pull request, ci | `ask_user` |
| `destructive-or-costly` | delete, production, paid, force, irreversible | `deny` |

The file is read from `registries/` in the folder the command runs in. When
that folder has none, the code reads the copy packaged in an installed Goals
(`goals/bundled_registries/permissions.yml`), and when there is no such copy, as
in a source checkout, `registries/permissions.yml` two folders above the module
(`_registry_path`). With no file at all, every request gets the no-match answer.

## 3. Your private memory

Two Markdown files in `~/.goals/user/` (or `$GOALS_HOME/user/`), outside every
project, written by `src/goals/user_memory.py`. You can open and edit both.

```mermaid
flowchart LR
    rec["goals decision record --by user"]
    obs["observations.md<br/>append-only: what you chose, in what context"]
    pref["preferences.md<br/>your standing rules"]
    userrec["goals user record, goals user interview,<br/>goals user import-insights"]
    digest["goals user digest<br/>and the end-of-goal digest"]
    sig["autonomy_signals"]
    rule["should_surface_decision"]
    prompt["goals next --full prompt<br/>User personalization section"]
    dash["dashboard memory panel"]
    rec --> obs
    obs -.->|"choices seen in several goals"| digest
    digest -.->|"you confirm one"| userrec
    userrec --> pref
    pref --> sig --> rule
    pref --> prompt
    pref --> dash
```

- **`observations.md`** gets one entry per decision you made: what you chose
  and the question it answered. Goals never invents a reason; a reason is kept
  only if one was recorded. A decision recorded with `--private`, or made by
  the agent, is not logged here. For decisions in the first phase, the reason
  stays on the goal and is not copied.
- **`preferences.md`** only changes when you state or confirm a preference
  (`goals user record`, the post-goal interview, or an import of your own
  insights). Goals never turns an observation into a preference on its own: at
  the end of a goal it lists choices you made in several goals and asks whether
  to keep one.
- **What preferences change**: `autonomy_signals` looks for preferences that
  pair an "ask" word with an "irreversible" or "risky" word (for example "ask
  before anything irreversible"). Those turn on the two preference tests in the
  decision rule above. Preferences also appear in the full `goals next --full`
  prompt and on the dashboard.

Separate from this, **project memory** (`.agent-workflow/self-evolution/memory.json`,
`src/goals/memory.py`) holds friction notes about the workflow itself, recorded
with `goals memory record` and turned into suggestions by `goals memory suggest`
and `goals loop improve`. It is about Goals, not about you.

## Box to file and function

| Box | File | Function |
|---|---|---|
| Decision rule | `src/goals/decisions.py` | `should_surface_decision` |
| Decision brief and explanation | `src/goals/decisions.py`, `src/goals/decision_workflows.py` | `build_decision_brief`, `render_decision_explanation`, `explain_decision_workflow` |
| Record a decision | `src/goals/decision_workflows.py` | `record_decision`, `_record_user_judgement_signal` |
| Permission check | `src/goals/permission_policy.py` | `decide_permission`, `load_permission_policies`, `_best_policy` |
| Policies | `registries/permissions.yml` | `permissions` |
| Memory paths | `src/goals/user_memory.py` | `goals_home`, `preferences_path`, `observations_path` |
| Observations | `src/goals/user_memory.py` | `record_observation`, `load_observations` |
| Preferences | `src/goals/user_memory.py` | `add_preference`, `load_preferences`, `forget_preference` |
| Ask-or-act signals | `src/goals/user_memory.py` | `autonomy_signals`, `build_personalization_context` |
| End-of-goal digest | `src/goals/user_memory.py`, `src/goals/phase_workflows.py` | `build_goal_memory_digest`, `accept_phase` |
| Project memory | `src/goals/memory.py` | `append_memory_entry`, `derive_memory_suggestions` |
