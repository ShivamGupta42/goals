# System context: who talks to what

[Back to the overview](../architecture.md)

Goals has no server and no database. It is a Python command-line tool (the
`goals` CLI) plus a plugin for Claude Code, and it keeps everything in plain
files. Your AI agent does the work; Goals keeps the plan, the proof and the
history.

## How to read this

- Rounded boxes are people or programs that act. Square boxes are files or
  folders.
- Solid arrows are calls or writes. Dotted arrows are reads.
- The plugin never holds logic of its own: its commands are prompt text for the
  agent, and its hooks run `goals hooks ...`, so every rule lives in the CLI.

```mermaid
flowchart TB
    you(["You"])
    agent(["Agent tool<br/>Claude Code or Codex"])
    plugin["Plugin folder<br/>commands, skills, hooks"]
    boot["scripts/plugin-bootstrap.sh"]
    cli(["goals CLI<br/>src/goals"])
    goaldir[".agent-workflow/goals/ID/<br/>events.jsonl, goal.json, HANDOFF.md"]
    spec[".goals/<br/>GOAL.md, goal-state.json"]
    ctx["AGENTS.md, CLAUDE.md<br/>managed block"]
    reg["registries/<br/>permissions.yml, profiles.yml"]
    usermem["~/.goals/user/<br/>preferences.md, observations.md"]
    git["git<br/>worktree per goal"]
    you -->|"types a request or /goals:next"| agent
    agent -->|"loads commands and skills"| plugin
    plugin -->|"hooks run"| boot
    boot -->|"installs once, then runs"| cli
    agent -->|"runs CLI commands in a shell"| cli
    cli -->|"appends events, rebuilds files"| goaldir
    cli -->|"exports"| spec
    cli -->|"goals context sync"| ctx
    cli -.->|"reads policy and profiles"| reg
    cli -->|"records your choices"| usermem
    cli -->|"creates worktree, reads HEAD"| git
```

What each part is:

- **You** state the goal, answer questions, and say "yes" when Goals asks.
  Your typed replies are recorded by a hook, so a checkpoint can cite your real
  words, not the agent's report of them.
- **The agent tool** (Claude Code or Codex) runs the model. It reads the
  plugin's command text, runs `goals` commands in a shell, and edits code.
- **The plugin folder** is this repository as Claude Code sees it:
  `.claude-plugin/plugin.json` names it, `commands/*.md` become the
  `/goals:...` slash commands, `skills/*/SKILL.md` are the bundled skills, and
  `hooks/hooks.json` wires three hooks.
- **The bootstrap script** (`scripts/plugin-bootstrap.sh`) installs the CLI from
  the plugin's own source the first time a hook runs, then calls `goals`. For
  hooks it always exits 0, so a broken install can never block your session.
- **The goals CLI** is the only code with rules in it. Entry point:
  `goals = "goals.cli:app"` in `pyproject.toml`.
- **The goal folder** `.agent-workflow/goals/<goal-id>/` is local run state.
  Goals adds it to `.git/info/exclude`, so it is never committed.
- **`.goals/`** is the portable copy of the goal, with local paths in check
  commands replaced, meant to be committed so another agent or session can pick
  the goal up.
- **Registries** are YAML files under `registries/`. Only two change behaviour:
  `permissions.yml` (who decides a tool or action) and `profiles.yml` (reusable
  proof rules for loop designs). `adapters.yml`, `agents.yml` and `gates.yml`
  are only shape-checked by `goals validate` and `goals check`.
- **Private user memory** lives in `~/.goals/user/` (or `$GOALS_HOME/user/`),
  outside every project. It holds your standing preferences and a log of
  choices you made. See [decisions and memory](decisions-and-memory.md).
- **git**: on `main` or `master` a new goal always gets its own worktree, a
  second checkout beside the repo at `<repo>-<goal-id>` on branch
  `goal/<goal-id>`. On a feature branch Goals works in place unless you pass
  `--worktree`. Outside git it works in place with no isolation.

## Two ways in

The same CLI serves two kinds of caller. The plugin path is the usual one; the
terminal path is the same commands typed by hand.

```mermaid
flowchart TB
    subgraph host["Inside Claude Code"]
        slash["/goals:next<br/>commands/next.md"]
        hook["hooks/hooks.json<br/>SessionStart, UserPromptSubmit, Stop"]
    end
    terminal(["You in a terminal"])
    shell["Agent's shell<br/>goals next, goals phase verify P3"]
    hookcmd["goals hooks session-start<br/>goals hooks user-prompt<br/>goals hooks stop"]
    app["src/goals/cli.py<br/>app"]
    slash --> shell
    hook --> hookcmd
    terminal --> app
    shell --> app
    hookcmd --> app
```

Codex has no plugin folder. `goals setup --agent codex` installs copies of
the bundled skills in `~/.agents/skills` and adds the reply hook
(`goals hooks user-prompt`) to Codex's hook file, and `goals context sync`
puts the active goal into `AGENTS.md`.

## Box to file and function

| Box | File | Function or entry |
|---|---|---|
| Plugin manifest | `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` | plugin name and version |
| Slash commands | `commands/*.md` | prompt text; `$ARGUMENTS` is what you typed |
| Hooks | `hooks/hooks.json` | runs `scripts/plugin-bootstrap.sh hooks <name>` |
| Bootstrap | `scripts/plugin-bootstrap.sh` | `ensure_goals` |
| goals CLI | `src/goals/cli.py` | `app` (Typer) |
| Hook backends | `src/goals/agent_hooks.py` | `session_start_payload`, `record_user_prompt`, `stop_payload` |
| Goal folder | `src/goals/storage.py` | `EventStore` |
| Goal creation and worktree | `src/goals/runtime.py` | `create_goal`, `resolve_workspace`, `write_workflow_gitignore` |
| Worktree path and branch | `src/goals/git_ops.py` | `create_worktree` |
| `.goals/` export | `src/goals/portability.py` | `export_snapshot` |
| Managed block | `src/goals/portability.py` | `sync_context_files`, `render_context_block` |
| Registries | `src/goals/registry.py`, `src/goals/permission_policy.py`, `src/goals/validation_profiles.py` | `validate_registries`, `load_permission_policies`, `load_validation_profiles` |
| User memory | `src/goals/user_memory.py` | `goals_home`, `preferences_path`, `observations_path` |
| Setup | `src/goals/setup.py` | `setup_agents` |

## Terms

- **Worktree**: a second working folder for the same git repository, on its own
  branch. Goals uses one per goal so your main checkout stays untouched.
- **Hook**: a command the agent tool runs at a fixed moment, such as when a
  session starts. Its output can add text to the conversation or stop the agent
  from ending its turn.
- **Managed block**: the part of `AGENTS.md` or `CLAUDE.md` between
  `<!-- goals:context:start -->` and `<!-- goals:context:end -->`. Goals
  rewrites only that part.
