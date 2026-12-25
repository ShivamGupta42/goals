---
name: goals-review
description: "Goals phase P4 (Review): a fresh-context helper tries to break the finished change; grade it against the agreed criteria and fix serious findings in a capped loop. Use when `goals next` shows P4. Not for building (P3), writing checks (goals-test) or shipping (goals-ship)."
---

# Goals Review

## Outcome rules, never traded away

| Rule | Measured by |
|---|---|
| 1. Someone other than the author reviews. | A helper ran in P4, after P3 was accepted; a `manual` P4 check gives its findings. Otherwise `known_gaps` says so. |
| 2. Every agreed criterion is graded on the real change. | `REVIEW.md` grades each `DP-`, `A-` and `P#.C#` id: met (rerunnable check or `path:line`), partly, unmet or unknown. |
| 3. The loop ends on zero serious findings or at the cap. | The last round lists no open serious finding, or a `needs_user` checkpoint lists what must change. |
| 4. No finding disappears quietly. | Each serious finding is fixed and re-reviewed, or `REVIEW.md` says why it was dropped. |
| 5. The limits hold. | At most 3 helper rounds and 3 runs of `goals phase review P4`; nothing after BLOCKED. |

## Steps

1. **Pin the scope.** Diff from the real base
   (`git merge-base HEAD <default branch>`) plus loose P3 `changed_files`.
   Collect the criteria (`goals next`, `goals assess journey --json`) and P3
   evidence. Finding no change or no criteria means BLOCKED (step 7).
2. **Brief a fresh helper** through the host's helper-agent tool (`Task` or
   `Agent` in Claude Code). Give it the diff, the criteria and the evidence,
   nothing else: no summary, verdict or hint. Never
   skip this for a small or prose change. Ask it to:
   - break the change: find an input, line or sentence that fails a criterion;
   - check every claim, number and name against its source;
   - flag leftovers (debug prints, scratch files) and repeated flaws;
   - rank findings serious (wrong, unsafe, criterion unmet) or minor, each
     with where, how it fails, and the fix;
   - pose 3 questions whose answers would sink its biggest findings, answer
     them, and withdraw what falls.

   The final report's first screen states the next action in the user's terms; its
   absence is a finding.
3. **Check each finding yourself**: reproduce it or read the line.
   Rejecting or downgrading one needs a written reason.
4. **Log the round** in `REVIEW.md`, beside the evidence draft, under
   `## Round <n>`: findings with rank and status, and criterion grades. A
   missing test is not missing behaviour; open the source. Changes nobody
   asked for are scope creep.
5. **Fix serious findings** the `goals-build` way: proof, change, rerun.
   Search for the same root cause; repair matches within this goal, put the
   rest in `known_gaps`. Minor findings are only listed.
6. **Re-review with a new helper**, briefed the same way, on the new diff.
   Serious findings your fixes caused count. Stop at a round with none or
   after round 3.
7. **BLOCKED.** At the cap or with context missing, record
   `goals checkpoint record <PHASE> review-blocked --kind approval --status needs_user --needs-user --title "<what blocks>" --summary "<each change needed to pass>"`.
   Stop reviewing; do not accept.
8. **Close a clean loop.** Record evidence, `goals phase verify P4`,
   `goals phase review P4`, then `goals phase accept P4`. That review reruns
   every check; redo a phase that fails. A third failed review prints BLOCKED.
   On
   BLOCKED in any phase, stop and go to step 7; never retry.

**No helper tool, or refused?** Don't retry. Review it yourself, add
"Self-review only; no helper agent" to `known_gaps`, and never call a
self-review independent.

## Recording proof

```json
{
  "changed_files": ["src/report.py"],
  "verifications": [
    {"covers": "P4.C1", "kind": "auto", "command": "pytest -q"},
    {"covers": "P4.C2", "kind": "auto", "command": "grep -q '^## Round' <review-path>"},
    {"covers": "P4.C2", "kind": "manual", "rationale": "Round 1: off-by-one, fixed. Round 2: nothing serious."},
    {"covers": "P4.C3", "kind": "auto", "command": "goals dashboard && test -s <review-path>"}
  ]
}
```

```bash
goals phase evidence P4 --file <evidence-draft>
goals phase verify P4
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
