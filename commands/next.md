---
description: Advance the active goal — work the current phase and record evidence.
---

Advance the active Goals goal.

1. Run `goals next --agent claude` and read the current phase, its goal, and
   acceptance criteria. Work **only** the current phase. It also names the
   skill to load for this phase: load it with the Skill tool before you start
   (`goals next --json` lists them under `skills`).
   Run each Goals command as one call, for example `cd <goal folder> && goals check` (a separate
   `cd` does not carry over to the next command). Run git as `git -C <goal folder> <args>`
   in a call of its own, because Claude Code refuses a call with both a `cd` and git.
   No `$var` or `( )` groups; write evidence with the Write tool, not a heredoc.
2. **Assess the phase before building** (PACERS). In P2 Inspect, load the
   `goals:goals-plan` skill with the Skill tool and follow it in full; the old
   name `goals-problem-solving` now means `goals-plan`.
   Break it into sub-problems, **hunt the assumptions you'll depend on**, and list
   the open questions. Record them so the user can trace the *why*:
   `goals assess assume "I'm assuming X" --building "…" --toward "…" --depends
   --phase <PHASE>` for each, and `goals assess breakdown --file breakdown.json`.
   Keep each `statement` plain enough for a high-school reader. In a research
   goal, give each `--subproblem` an `--adds "<what is new>"`. Before the P2
   review, a new goal needs `goals assess kind build` (or `research`) and
   `goals assess budget --tokens <n> --hours <h> --finish
   "<condition>"`; when data or a tool may be missing, add
   `goals assess precondition "<command>" --for "<question>"`. A check that reads
   a file can record it: `goals phase verify <PHASE> --input <path>`, so a later
   change to the file makes the proof stale.
3. Make the change (in P3 Execute, load the `goals:goals-build` skill with the
   Skill tool and follow it), then **prove it by execution, not description**. First
   **invert** — try to break it: how could it fail (boundaries/signs, time/locale,
   empty/huge, concurrency, storage or network failing)? Fix each, guard it with a
   check, or — if it's a premise you're relying on — record it as a load-bearing
   assumption. Then for each acceptance criterion AND each load-bearing assumption,
   write a runnable check that fails if it's wrong (a check that can't fail proves
   nothing; load the `goals:goals-test` skill with the Skill tool for this). List them in the evidence `verifications` (each `covers` a criterion or
   an assumption id). Run `goals phase evidence <PHASE> --file <evidence.json>`,
   then `goals phase verify <PHASE>` — the engine runs your checks and records the
   real results; you cannot pass one yourself. Fix until every automated check
   passes.
4. In every phase, run `goals phase review <PHASE>`; fix anything it flags; when
   it passes, run `goals phase accept <PHASE>`. (In P4 Review, first load
   the `goals:goals-review` skill with the Skill tool and follow it: a fresh helper agent (`Task`/`Agent`) gets only the
   diff, the criteria and the evidence, tries to break the change, and you fix
   its serious findings and re-review, for at most 3 rounds.) If a review prints
   BLOCKED, stop: record a `needs_user` checkpoint listing what must change;
   never retry.
5. Run `goals check`. If it says you're waiting on the user, ask one
   plain-language question using its wording and stop. Otherwise continue to the
   next phase. When every phase is accepted and the user wants the work
   published, load the `goals:goals-ship` skill with the Skill tool and follow it;
   it stops at the pull request.
6. Before you stop or hand off, run `goals note --stopped "…" --next "…"` (add
   `--tried "…"` or `--question "…"`, up to 3 each) so a fresh session starts where
   you left off. If `goals next` lists commits "Since the last record", name them
   by hash and build on them instead of redoing that work.

End every turn with the goal pin (~4 lines), sourced from `goals check`, so the
dashboard link and status stay on screen:

```
---
📌 **<goal objective>** · Phase <current>/<total> (<n> accepted)
Waiting on: <"you — <one-line ask>" or "nothing — agent is working">
Dashboard: <file:// link from goals check, click to open>   ·   Next: `goals next --agent claude`
```
