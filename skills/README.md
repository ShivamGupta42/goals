# Goals Skills

This directory contains Goals' bundled skills. They are packaged into the wheel
as `goals/bundled_skills` and can be copied into Claude or Codex skill dirs with
`goals skills install`.

## When To Add Or Update A Skill

Use a skill when a lesson should change future agent behavior, not merely record
what happened once.

- Add or update a skill after repeated friction, a high-severity mistake, or a
  cross-project lesson that changes how agents should work.
- Keep one-off observations in self-evolution memory or docs until they repeat.
- Prefer updating an existing skill when the behavior belongs to an existing
  workflow.
- Add a new skill only when it has a distinct trigger, workflow, or reusable
  resource set.

## Skill Shape

- Each skill lives in a folder whose name exactly matches frontmatter `name`.
- Each skill must have `SKILL.md` with YAML frontmatter containing only `name`
  and `description`.
- Write `description` as the trigger: what the skill does and when an agent
  should use it.
- Keep `SKILL.md` concise. Use optional `scripts/`, `references/`, and `assets/`
  when deterministic code, detailed reference material, or output resources are
  needed.
- Do not add README, install guide, changelog, or other auxiliary docs inside an
  individual skill folder.

## Workflow Skills

These skills carry an agent through a goal's phases. Each one names its phase
in its `description`.

| Skill | Phase | Job |
|---|---|---|
| `goals-plan` | P2 Inspect | Map the project, pick a path from real options, and turn each measurable criterion into something the P3 gate checks. Replaces `goals-problem-solving`. |
| `goals-build` | P3 Execute | Make the smallest complete change and back each criterion with a check Goals runs itself. |
| `goals-test` | P1 criteria, P3/P4 checks | Write criteria a check could fail, and plant bugs to prove each check catches them. |
| `goals-review` | P4 Review | Have a fresh-context helper try to break the change, grade it against the agreed criteria, and fix serious findings in a loop capped at 3 rounds. |
| `goals-ship` | After P4 | Commit only the goal's files, open a pull request from the evidence, record the link. Never merges. |
| `goals-reflect` | After finish | Turn what happened into 1 to 5 recorded lessons; file engine findings upstream only with the user's yes. |

## Shared Unattended Block

Every workflow skill ends with a section headed `## When nobody is watching`
that holds the text below, word for word. It covers runs where nobody is around
to reply: the question is stored as a checkpoint first, unblocked work carries
on, and the agent then stops. Edit it here first, then copy the same
text into every workflow skill. `tests/test_workflow_skills.py` fails if a
workflow skill's copy drifts from this one.

<!-- unattended-block:start -->
- An open question must never just sit in chat. Find facts on your own.
- For a routine choice, take the safe default that can be undone and log it:
  `goals decision record "<question>" --choice "<what you chose>" --by agent`.
- If the decision belongs to the user, write the question down before you ask:
  `goals checkpoint record <PHASE> <id> --kind approval --status needs_user --needs-user --title "<the question>" --summary "<your recommended answer; what it blocks>"`.
  Use `--kind understanding` for questions about meaning.
- Next, complete everything the answer cannot change, then hand the turn back.
- Only the user's reply closes that checkpoint. Silence never counts as agreement.
- Reach for `--unverified` only on the user's instruction, such as when the
  host has no way to record their answer.
<!-- unattended-block:end -->

## Validation

- Run `uv run pytest tests/test_skill_hygiene.py tests/test_skill_discovery.py tests/test_workflow_skills.py -q`
  after changing bundled skills.
- Command references such as `goals loop improve` must resolve to real CLI
  commands.
- Release checks must confirm every source skill appears in the built wheel.
