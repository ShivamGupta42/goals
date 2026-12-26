---
name: goals-plan
description: "Goals phase P2 (Inspect): turn what the user agreed to into a brief, tested plan via PACERS and an assumption hunt. Use when `goals next` shows P2 or a goal needs splitting before code; also answers to the old name `goals-problem-solving`. Not for finding the want (P1), building (P3), reviewing (P4) or a one-line fix."
---

# Goals Plan

Look first, choose a path, and only then write tasks.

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
2. **Map what exists.** Find the files, commands, tests and limits that matter,
   and existing answers (records, notes, earlier results); cite `path:line`. One
   empty search proves nothing: log an open question.
3. **Assess.** Restate the want as a problem a test could settle. Ask why until
   the answer stops moving (`--why`). Split it into parts. If it recurs, name
   what feeds it (`--system`).
4. **Hunt assumptions.** List what you take for granted about code,
   data, users and tools. Mark those the plan rests on that a P3 check
   could disprove:
   `goals assess assume "I'm assuming ..." --building "<what>" --toward "<part>" --depends --phase P3`.
5. **Choose.** Weigh the smallest or reuse option, one other path, and doing
   nothing on the same limits: effort, risk, undo cost, side effects. Favour
   the undoable:
   `goals decision record "How to build <x>" --choice "<path>" --by agent --phase P2 --why "<reason>; rejected <other>"`.
6. **Write the tasks.** Each has one outcome, its inputs, and a check that
   could fail; in a research goal, give each part
   `--adds "<what is new>"` (beyond existing answers). Fragile or widely used pieces go first, then one narrow path
   through the whole flow, then details. No circular waits.
7. **Make criteria count.** Each measurable criterion inside the agreed want
   becomes
   `goals assess want "<property> — <meaning here>" --proof auto --phase P3`.
   New or changed wants need the user's yes, via a checkpoint.
8. **Attack the plan once.** Use a fresh-context helper, or picture the plan
   failing and say it was not independent. Fix findings
   or list them under Known gaps.
9. **Close.** Record it all (below) and the agreed
   `goals assess budget --tokens <n> --hours <h> --finish "<text>"`; if data or
   tools may be missing, `goals assess precondition "<command>" --for "<question>"`.
   Fix what `goals phase review P2` flags, then `goals phase accept P2`.

## Recording the plan

Parts, tasks and open questions:

```bash
goals assess breakdown --phase P2 --problem "<want, as a testable problem>" \
  --pause "<what the pause caught>" --why "<why 1>" --why "<why 2>" \
  --subproblem "<part> | T1 <task> (needs: none; check: <cmd>) | <open question>"
```

Write `PLAN.md` beside the evidence draft `goals next` prints (git ignores it).
Open with what, why, how long, and the call you need. Then a "Risks and limits" heading, each task with "worked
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
