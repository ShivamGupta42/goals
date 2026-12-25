# How Goals works: architecture

Goals runs the workflow; your AI agent does the work. Goals is a Python CLI
(`goals`) plus a plugin for Claude Code. It keeps each goal's plan, decisions
and proof in plain files in your repository, and it accepts a step only after
the engine itself has run the checks for it.

This page is the map. Each topic has its own page under
[`architecture/`](architecture/), with diagrams, a plain-English guide to
reading them, and a table from each box to the file and function behind it.

## The whole system on one screen

```mermaid
flowchart TB
    you(["You"])
    agent(["Agent tool<br/>Claude Code or Codex"])
    plugin["Plugin<br/>slash commands, skills, hooks"]
    cli(["goals CLI<br/>src/goals/cli.py"])
    wf["Workflows<br/>start, next, phase steps, check"]
    core["Core<br/>event log, review gate"]
    log["events.jsonl<br/>the record, append-only"]
    derived["Derived files<br/>goal.json, HANDOFF.md, dashboard, .goals"]
    mem["Private memory<br/>~/.goals/user"]
    reg["registries/<br/>permissions, profiles"]
    you -->|"goal, replies, yes"| agent
    agent --> plugin
    agent -->|"runs the CLI"| cli
    plugin -->|"hooks"| cli
    cli --> wf --> core --> log
    log --> derived
    wf --> mem
    core -.-> reg
```

How to read it: you talk to your agent tool. The agent reads the plugin's
command text and runs `goals` commands; the plugin's hooks also call `goals`.
Every change to a goal is one new line in its event log, and every other file
(the snapshot, the handoff note, the dashboard, the portable `.goals/` copy) is
rebuilt from that log.

Box to file, with the page that explains each:

| Box | File and function | Detail page |
|---|---|---|
| Plugin | `.claude-plugin/plugin.json`, `commands/*.md`, `skills/*/SKILL.md`, `hooks/hooks.json` | [system context](architecture/system-context.md), [skills](architecture/skills.md), [hooks](architecture/hooks.md) |
| goals CLI | `src/goals/cli.py`, `app` | [module map](architecture/module-map.md) |
| Workflows | `src/goals/workflows.py` (`next_workflow`), `src/goals/phase_workflows.py` | [walkthrough](architecture/walkthrough-next.md) |
| Core | `src/goals/runtime.py` (`append_event`, `run_gate`), `src/goals/gates.py` (`review_phase`), `src/goals/storage.py` (`EventStore`) | [goal lifecycle](architecture/goal-lifecycle.md), [proof](architecture/proof.md) |
| events.jsonl | `.agent-workflow/goals/<id>/events.jsonl`, written by `EventStore.append` | [storage and events](architecture/storage-and-events.md) |
| Derived files | `src/goals/projections.py`, `src/goals/handoff.py`, `src/goals/portability.py` | [storage and events](architecture/storage-and-events.md) |
| Private memory | `src/goals/user_memory.py` | [decisions and memory](architecture/decisions-and-memory.md) |
| registries | `registries/*.yml`, read by `src/goals/permission_policy.py` and `src/goals/validation_profiles.py` | [decisions and memory](architecture/decisions-and-memory.md) |

Four ideas carry the design:

1. **The log is the record.** `events.jsonl` is only ever appended to; the
   current state is rebuilt by replaying it. A goal survives `/clear`, a new
   session, or a different agent.
2. **Proof is run, not reported.** The agent declares checks;
   `goals phase verify` runs them and stores the real exit codes; the review
   passes only on checks that ran and passed.
3. **Your yes is recorded, not claimed.** A hook saves what you type. Once the
   agent has recorded what you want, the first phase cannot be accepted until
   your checkpoint is closed on a reply that hook saved (or closed with a "not
   verified" label). With `GOALS_UNATTENDED` set, the saved reply is required
   in every case.
4. **Limits are plain code.** An opt-in Stop hook keeps the agent working, and
   hands control back after too many failed reviews or your token ceiling. No model
   judges anything.

## Reading order

1. [System context](architecture/system-context.md): you, the agent tool, the
   plugin, the CLI, the files on disk, registries and private memory.
2. [Module map](architecture/module-map.md): the 60-odd modules in `src/goals/`,
   grouped into six layers, with arrows checked against the real imports.
3. [Goal lifecycle](architecture/goal-lifecycle.md): phases P1 Confirm, P2
   Inspect, P3 Execute and P4 Review, the gates between them, the failed-review
   cap and `GOALS_UNATTENDED`.
4. [Storage and events](architecture/storage-and-events.md): what lives in
   `.goals/` and `.agent-workflow/goals/<id>/`, the 20 event types, and how the
   state, `HANDOFF.md` and the brief are rebuilt.
5. [Proof](architecture/proof.md): evidence, verify, review, accept.
6. [Hooks](architecture/hooks.md): SessionStart, UserPromptSubmit and Stop as
   sequence diagrams.
7. [Skills](architecture/skills.md): which skill serves which phase, and how
   each one reaches the agent.
8. [Decisions, permissions and memory](architecture/decisions-and-memory.md):
   when the agent must ask you, and what Goals remembers about you.
9. [Runner and bench](architecture/runner-and-bench.md): the headless session
   starter and the test bench, with what is built and what is planned.
10. [Walkthrough of `/goals:next`](architecture/walkthrough-next.md): one path
    through the code, file by file.

For behaviour details (the memory loop, handoff notes, the Stop gate) see
[`subsystems.md`](subsystems.md).

A real goal's dashboard, showing its building journey:

![Goal dashboard](assets/dashboard-hero.png)

## Checking and rendering the diagrams

The diagrams are Mermaid code blocks. GitHub draws them when it shows the
Markdown, so there are no image files to keep in sync.

To render them on your own machine (for example to catch a syntax error before
you push), point the Mermaid CLI at a page and an output folder outside the
repo:

```bash
npx -y @mermaid-js/mermaid-cli -i docs/architecture/hooks.md -o /tmp/arch-check/hooks.md
```

It writes one SVG per diagram next to the output file and exits non-zero when a
diagram does not parse. Do not commit the SVGs.

`tests/test_architecture_docs.py` keeps these pages honest. It fails when a
page names a `src/goals/` path that does not exist or a `goals` command that the
CLI does not have, when a module in `src/goals/` is missing from the module
map, or when the module map's layer arrows disagree with the real imports.
