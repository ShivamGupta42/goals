# Skills: which one runs in which phase, and how

[Back to the overview](../architecture.md)

A **skill** is a folder with a `SKILL.md` file: written instructions an agent
loads when the skill's description matches the task. Goals ships ten of them
under `skills/`. They hold no code that Goals runs; they tell the agent how to
work inside a phase. The engine still decides what counts as done.

## How to read this

- The first diagram puts each workflow skill next to the phase it serves.
  Dotted arrows are skills any phase can use.
- The second diagram shows how a skill file reaches an agent.
- The tables say which slash command points the agent at which skill.

## Skills per phase

```mermaid
flowchart LR
    P1["P1 Confirm"]
    P2["P2 Inspect"]
    P3["P3 Execute"]
    P4["P4 Review"]
    after["After P4 is accepted"]
    done["After the goal ends or stalls"]
    discovery["goals-discovery"]
    plan["goals-plan"]
    build["goals-build"]
    test["goals-test"]
    review["goals-review"]
    ship["goals-ship"]
    reflect["goals-reflect"]
    anyphase["Any phase"]
    helpers["goals-architecture-map<br/>goals-architecture-diagram<br/>goals-decision-explainer"]
    P1 --> discovery
    P1 --> test
    P2 --> plan
    P3 --> build
    P3 --> test
    P4 --> review
    P4 --> test
    after --> ship
    done --> reflect
    anyphase -.-> helpers
```

| Skill | Phase | Job |
|---|---|---|
| `goals-discovery` | P1 Confirm | Start from your pain, describe the feel of a good result, name what is still unclear, and get your explicit yes before building |
| `goals-plan` | P2 Inspect | Look at the project, choose a path from real options, and turn each measurable criterion into something the P3 review checks |
| `goals-build` | P3 Execute | Make the smallest complete change and back each criterion with a check the engine runs |
| `goals-test` | P1 criteria, P3 and P4 checks | Write criteria a check could fail; plant bugs to prove each check catches them |
| `goals-review` | P4 Review | A fresh helper agent tries to break the change; fix serious findings in at most 3 rounds |
| `goals-ship` | after P4 | Commit only the goal's files and open a pull request; never merge |
| `goals-reflect` | after the goal | Record 1 to 5 lessons in memory; offer engine findings upstream only with your yes |
| `goals-architecture-map` | any | Show the goal's own architecture map |
| `goals-architecture-diagram` | any | Render that map, or a loop design, as Mermaid or Excalidraw |
| `goals-decision-explainer` | any | Explain a decision in plain words and say whether it needs you |

Each workflow skill ends with the same section for runs where nobody is
watching. Its text lives in `skills/README.md`, and
`tests/test_workflow_skills.py` fails when a copy drifts.

## How a skill reaches the agent

```mermaid
flowchart TB
    src["skills/NAME/SKILL.md<br/>in this repo"]
    plugin["Claude Code plugin<br/>lists it as goals:NAME"]
    wheel["Installed package<br/>goals/bundled_skills"]
    claude["~/.claude/skills"]
    codex["~/.agents/skills"]
    disc["skill_discovery.discover_skills<br/>goals skills list, capability check"]
    src --> plugin
    src -->|"pyproject force-include"| wheel
    wheel -->|"goals setup or goals skills install"| claude
    wheel -->|"goals setup --agent codex"| codex
    claude -.-> disc
    codex -.-> disc
    wheel -.-> disc
```

- **Claude Code with the plugin**: the plugin folder's `skills/` directory is
  loaded with the plugin, so each skill is listed under the plugin's name
  (for example `goals:goals-plan`).
- **Copied installs**: the wheel carries the skills as `goals/bundled_skills`
  (the `force-include` table in `pyproject.toml`). `goals setup --agent claude`
  copies them into `~/.claude/skills` and `goals setup --agent codex` into
  `~/.agents/skills`; `goals skills install --target claude` (or `codex`, or
  `both`) does the copy on its own. A skill of the same name that differs from
  the bundled one is kept, unless you pass `--force` to `goals skills install`.
- **Discovery**: `discover_skills` in `src/goals/skill_discovery.py` scans
  `~/.claude/skills`, `~/.agents/skills`, the older `~/.codex/skills`, and the
  bundled folder, one level deep. `goals skills list` prints the result, and
  the capability check uses it to tell whether a phase's needs are covered.

## Who points the agent at a skill

For the four default phases, `goals next` names the skill to load.
`PHASE_SKILLS` in `src/goals/phase_skills.py` is the one table:

| Phase | Load now | Load later in the phase |
|---|---|---|
| P1 Confirm | `goals-discovery`, only if the goal is open-ended or vague | `goals-test`, when writing the criteria |
| P2 Inspect | `goals-plan` | none |
| P3 Execute | `goals-build` | `goals-test`, when writing the checks |
| P4 Review | `goals-review` | `goals-test`, when testing that the checks catch bugs |

`skills_for_phase` names each skill the way the agent can load it. For Claude
Code that is `goals:NAME` with the Skill tool. For Codex it is `$NAME`, with the
`SKILL.md` path as a fallback. The text prompt carries a "load the ... skill
now" line, and `goals next --json` has a `skills` list. A hand-built loop phase
gets no skill line, even when it reuses an id such as `P1`.

Phase one is the one conditional line. The model, not Goals, judges whether the
goal is clear. For a goal that already says what to change and what the result
should do, the line says to skip both skills and not to record a pain or a wanted
property in P1, because either record makes Goals wait for your yes. With
`GOALS_UNATTENDED` set the line says to ask for the yes instead, because the gate
refuses P1 without one. A question asked before that yes gets its own checkpoint
(`question-1`), so its answer cannot close the `alignment` one.

The slash-command text names the same skills, plus the two that belong to no
phase:

| Command | File | Skills it names |
|---|---|---|
| `/goals:create` | `commands/create.md` | `goals-discovery` first when the goal is open-ended or vague, then `goals-plan`, then the phase loop |
| `/goals:discover` | `commands/discover.md` | `goals-discovery` |
| `/goals:next` | `commands/next.md` | `goals-plan` in P2, `goals-build` in P3, `goals-test` for checks, `goals-review` in P4, `goals-ship` when you want it published |
| `/goals:critique` | `commands/critique.md` | `goals-reflect` (the old name of this step) |
| `/goals:diagram` | `commands/diagram.md` | none; runs `goals diagram` directly |
| `/goals:check`, `/goals:import`, `/goals:improve` | `commands/*.md` | none; CLI only |

Two places in the engine do name skills:

- **Loop designs.** A custom loop can list skills per phase. `to_snapshot` in
  `src/goals/loop_builder.py` copies them into the phase's
  `PhaseProtocol.skills`, `.goals/GOAL.md` prints them as "Required skills", and
  `goals loop check` flags a skill that is not installed (`unknown-skill` in
  `src/goals/loop_check.py`). Renamed skills still count:
  `goals-problem-solving` now means `goals-plan`, and `goals-critique` means
  `goals-reflect` (`RETIRED_SKILL_NAMES`).
- **The completion note.** When the last phase is accepted,
  `accept_phase` in `src/goals/phase_workflows.py` suggests `/goals:critique`.

## Capability check

Before relying on a browser, a service or a named skill, the agent can run
`goals capability check`. `analyze_capabilities` in `src/goals/capabilities.py`
infers what the goal needs from its text (or from an explicit `skill:NAME`),
compares that with the discovered skills, and reports each gap as `available`,
`needs_install` (bundled but not copied in), `missing_for_agent` (installed for
the other agent) or `missing`. Gaps also show in `goals check` and the
dashboard.

## Box to file and function

| Box | File | Function or entry |
|---|---|---|
| Skill files | `skills/*/SKILL.md` | frontmatter `name` and `description` only |
| Shared unattended section | `skills/README.md` | between the `unattended-block` markers |
| Bundled into the wheel | `pyproject.toml` | `[tool.hatch.build.targets.wheel.force-include]` |
| Skill per phase | `src/goals/phase_skills.py` | `PHASE_SKILLS`, `skills_for_phase` |
| Bundled folder lookup | `src/goals/skill_discovery.py` | `bundled_skills_root` |
| Discovery | `src/goals/skill_discovery.py` | `discover_skills` |
| Install copies | `src/goals/skill_discovery.py`, `src/goals/setup.py` | `install_bundled_skills`, `_install_skills` |
| Skill commands | `src/goals/skill_workflows.py` | `list_skills`, `install_skills`, `preflight_skills`, `import_skill` |
| Skills in loop designs | `src/goals/loop_builder.py`, `src/goals/loop_check.py` | `to_snapshot`, `check_loop` |
| Capability check | `src/goals/capabilities.py` | `analyze_capabilities` |
