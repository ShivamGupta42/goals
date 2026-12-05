---
name: goals-build
description: "Phase P3 (Execute) of a Goals goal: make the smallest complete change and prove every P3 criterion with checks the engine runs. Use when `goals next` shows P3 or a fix is needed inside an active goal. Not for finding what the user wants (P1), choosing the approach (P2) or reviewing the result (P4)."
---

# Goals Build

Change as little as possible, finish what you change, and let the engine
decide whether it works.

## Outcome rules, never traded away

| Rule | Measured by |
|---|---|
| 1. Every P3 criterion and every `DP-` or `A-` id bound to P3 has an `auto` check that passed. | `goals phase verify P3` and `goals phase review P3` both pass. |
| 2. Every check can fail. | Each new check was seen failing once, or `notes` says why not. |
| 3. The change stays inside the goal. | Every path in `git diff --name-only` is in `changed_files`. |
| 4. Nothing only the user can decide is decided silently. | Each such choice is a `needs_user` checkpoint shown by `goals check`. |
| 5. Gaps are written down. | Unfinished work and out-of-scope findings are in `known_gaps`. |

## Steps

1. **Load the phase.** Read the P3 criteria and `DP-` ids from `goals next`,
   and the assumptions from `goals assess journey`. If a task hangs on an open
   product choice, record a checkpoint (last section) and build what does not
   depend on it. Routine coding choices are yours.
2. **Order the work.** Start only tasks whose inputs are settled. Risky or
   shared pieces first, then a thin end-to-end path, then details. Parallel
   helpers each get their own files.
3. **Invert before you build.** List how the change could break (edges,
   empty or huge input, time zones, concurrency, failing dependencies). Fix
   each, add a check for it, or record it as a load-bearing assumption with
   `goals assess assume "I'm assuming ..." --depends --phase P3`.
4. **Make the smallest complete change.** No side refactors, no abstraction for
   a need nobody stated. Error paths and tests are part of the change.
5. **For every fix:** write down what will prove it, make the change, run that
   proof, and check the code around it still works. Then search the repo for
   the same root cause. Fix the copies inside this goal's scope; list the rest
   in `known_gaps` and leave them alone.
6. **When the evidence says the plan is wrong,** stop only the affected work.
   Mark the assumption broken
   (`goals assess assume "<statement>" --id <A-id> --status broken`) and log the
   new approach with `goals decision record`. If the agreed outcome itself must
   change, ask the user through a checkpoint; only after their yes run
   `goals assess revise --reason "<what changed>"`.
7. **Not done until its checks pass.** Record proof (next section), run
   `goals phase review P3`, fix what it flags, then `goals phase accept P3`.
8. **Commit carefully.** Stage only your changed files, by name. Never
   `git add -A`; never stash, reset or discard others' work.

## Recording proof

```json
{
  "changed_files": ["src/dates.py", "tests/test_dates.py"],
  "verifications": [
    {"covers": "P3.C2", "kind": "auto", "command": "pytest tests/test_dates.py -q"},
    {"covers": "DP-1a2b3c4d", "kind": "auto", "command": "pytest tests/test_dates.py -q -k leap"}
  ],
  "known_gaps": ["Same bug in scripts/report.py, outside this goal; not changed."],
  "notes": "Leap test failed before the fix, passes after."
}
```

```bash
goals phase evidence P3 --file evidence.json
goals phase verify P3
```

- Each `covers` names one id (`P3.C#`, `DP-` or `A-`); every id needs one.
- `DP-` and `A-` ids accept only a passing `auto` check. A `manual` check needs
  a `rationale`, covers only `P3.C#`, and never counts under `GOALS_UNATTENDED`.
- Only the engine sets `ran` and `passed`; never claim a pass in prose.
- Re-recording evidence clears results: rerun `goals phase verify P3`.
- A failing check means fixing the code, or the check if it is wrong (say which
  in `notes`). Never weaken a check to turn it green.

## When nobody is watching

- Never leave a question hanging in chat. Look facts up yourself.
- For a routine choice, take the safe default that can be undone and log it:
  `goals decision record "<question>" --choice "<what you chose>" --by agent`.
- For a choice only the user can make, save the question before asking it:
  `goals checkpoint record <PHASE> <id> --kind approval --status needs_user --needs-user --summary "<question, your recommended answer, what it blocks>"`.
  Use `--kind understanding` when the question is what they meant.
- Then finish all work that does not depend on the answer, and end your turn.
- Never close that checkpoint yourself, and never take silence as a yes.
- Use `--unverified` only when the user tells you to, for example on a host
  that cannot record their reply.
