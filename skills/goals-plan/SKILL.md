---
name: goals-plan
description: "Goals phase P2 (Inspect): turn what the user agreed to into a brief, tested plan via PACERS and an assumption hunt. Use when `goals next` shows P2 or a goal needs splitting before code; also answers to the old name `goals-problem-solving`. Not for finding the want (P1), building (P3), reviewing (P4) or a one-line fix."
---

# Goals Plan

Look first, choose a path, and only then write tasks.

Of PACERS (Pause, Assess, Choose, Execute, Review, Systemize), this skill runs
the first three. Execute is P3 (`goals-build`), Review is P4, and Systemize
comes later.

## Outcome rules, never traded away

| Rule | Measured by |
|---|---|
| 1. Claims about today's code point at a source. | Each cites `path:line` or command output. |
| 2. The path is picked before tasks, from two or more options. | A P2 decision names the rejected option. |
| 3. The P3 gate demands every measurable criterion. | Each is a P3 `DP-` or load-bearing `A-` id. |
| 4. Nothing is made up. | Unsourced numbers are marked guesses and open questions. |
| 5. The agreed want never changes quietly. | Each change has a `needs_user` checkpoint, then `goals assess revise`. |
| 6. P2 closes on checks the engine ran. | `goals phase verify P2` and `goals phase review P2` pass. |

## Steps

1. **Pause.** Are you solving the user's problem, or grabbing the first answer
   that feels done? Note it in `--pause`.
2. **Map what exists.** Find the files, commands, tests and limits that matter;
   cite `path:line`. One empty search proves nothing: log an open question.
3. **Assess.** Restate the want as a problem a test could settle. Ask why until
   the answer stops moving (`--why`). Split it into parts. If it recurs, name
   what feeds it (`--system`).
4. **Hunt assumptions.** List, plainly, what you take for granted about code,
   data, users and tools. Mark those the plan rests on that a P3 check
   could disprove:
   `goals assess assume "I'm assuming ..." --building "<what>" --toward "<part>" --depends --phase P3`.
5. **Choose.** Weigh the smallest or reuse option, one other path, and doing
   nothing on the same limits: effort, risk, undo cost, side effects. Favour
   the undoable:
   `goals decision record "How to build <x>" --choice "<path>" --by agent --phase P2 --why "<reason>; rejected <other>"`.
6. **Write the tasks.** Each has one outcome, its inputs, and a check that
   could fail. Fragile or widely used pieces go first, then one narrow path
   through the whole flow, then details. No circular waits.
7. **Make criteria count.** Each measurable criterion inside the agreed want
   becomes
   `goals assess want "<property> — <meaning here>" --proof auto --phase P3`.
   New or changed wants need the user's yes, via a checkpoint.
8. **Attack the plan once.** Use a fresh-context helper, or picture the plan
   failing in six months and say that pass was not independent. Fix each
   finding or list it under Known gaps.
9. **Close.** Record it all (below), fix what `goals phase review P2` flags,
   then `goals phase accept P2`.

## Recording the plan

Record the parts, tasks and unanswered questions:

```bash
goals assess breakdown --phase P2 --problem "<want, as a testable problem>" \
  --pause "<what the pause caught>" --why "<why 1>" --why "<why 2>" \
  --subproblem "<part> | T1 <task> (needs: none; check: <cmd>) | <open question>"
```

Write `PLAN.md` in the folder of the evidence draft `goals next` prints; Goals
keeps it out of git. Open with what you will do, why, the time it takes, and
the call you need. Then a "Risks and limits" heading, each task with "worked
when" and "drop when", "Not now" and "Known gaps".

Prove both P2 criteria:

```json
{
  "changed_files": [],
  "verifications": [
    {"covers": "P2.C1", "kind": "auto", "command": "test -f src/dates.py && pytest --collect-only -q"},
    {"covers": "P2.C2", "kind": "auto", "command": "grep -q '^## Risks and limits' <plan-path>"}
  ]
}
```

```bash
goals phase evidence P2 --file <evidence-draft>
goals phase verify P2
```

## When nobody is watching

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
