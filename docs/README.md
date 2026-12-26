# Goals Docs

> **Reading order:** start with [`FOR_HUMANS.md`](FOR_HUMANS.md) if you're the person overseeing the AI.
> Then [`architecture.md`](architecture.md) for system diagrams, and
> [`GOAL_EXECUTION_MEMORY.md`](GOAL_EXECUTION_MEMORY.md) for how it learns your preferences.

Start with the root `README.md` for user-facing setup and workflow commands.
This directory holds deeper design notes and long-lived project context.

## Guides

- `unattended-runs.md` - running a goal with nobody watching
  (`goals run --unattended`): quick start, limits, what a session may run, exit
  codes, troubleshooting, and how far to trust it.
- `subsystems.md` - behavior reference for the durable subsystems: the
  self-evolution memory loop, the decision rule, and the enforced stop gate.
- `GOAL_EXECUTION_MEMORY.md` - the private, hand-editable goal-execution memory
  (`~/.goals/user/`): situated observations vs. durable preferences, and how
  preferences steer the ask-vs-act gate.
- `plans/2026-09-25-how-a-goal-run-should-go.md` - locked decisions for a goal
  run: opening talk, short vs long jobs, memory, and a terminal side panel.
  Partly built; the file says which part.
- `skill-evolution/README.md` - when repeated workflow friction should become a
  skill update.
- `DOGFOOD_FINDINGS.md` - observations from using Goals on itself.
- `WORKFLOW_IMPROVEMENTS.md` - improvement list from real-world goal loop
  simulations.
- `LOOP_IMPORT.md` - importing external loops/catalogs and validating them with
  profile-backed proof requirements.
- `goals-repo-guide.html` - generated visual guide to the repository.

## Maintenance

- Keep command examples aligned with the Typer CLI. Stale `goals ...` examples
  should fail `tests/test_skill_hygiene.py`.
- Keep docs honest about setup: `goals setup` installs agent integration pieces,
  while `goals context sync` writes managed context blocks into `AGENTS.md` and
  `CLAUDE.md`.
- Prefer updating these docs over adding new top-level taxonomies unless the new
  structure becomes a real interface.
