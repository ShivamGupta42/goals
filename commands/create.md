---
description: Start a new Goals-managed goal and begin its first phase.
argument-hint: <objective>
---

Start a durable, reviewable goal for: **$ARGUMENTS**

1. Run `goals start "$ARGUMENTS" --agent claude`. On `main`/`master` this creates
   an isolated worktree (it prints the path); on a feature branch it may work
   in place. **Do all work for this goal in the path it printed.** If it created
   a worktree, run each Goals command as one call, for example
   `cd <path> && goals check` (a separate `cd` does not carry over to the next command). Run git as
   `git -C <path> <args>` in a call of its own, because Claude Code refuses a call
   with both a `cd` and git. Edit files by absolute path, and write the evidence
   file with the Write tool, not a shell heredoc. The user never has to `cd`.
2. **Understand the goal first — phase one.** If the goal already says what to
   change and what the result should do, skip this step and do not ask for a
   yes: do not run `goals assess pain` or `goals assess want` in phase one,
   because either one makes Goals wait for the user's yes. (With
   `GOALS_UNATTENDED` set the yes is still needed, and `goals next` says how to
   ask.) If the goal is open-ended or vague, load the `goals:goals-discovery`
   skill with the Skill tool and follow it. Record each question as a checkpoint
   before you ask it; one asked before the final yes gets its own id
   (`question-1`), as the skill shows. Before
   framing or building, start from the user's **pain points and friction** (not
   features; `goals assess pain`), draw out the **properties and feel** of a good
   outcome (`goals assess want`, each with how it's proven), and **name
   what you don't yet understand** instead of assuming it. Reflect their goal back
   in plain English, lay out the approach with **honest pros/cons a non-technical
   person can weigh** (`goals decision record --by agent --phase P1`), and record the alignment
   question as an `understanding` checkpoint that needs the user
   (`goals checkpoint record P1 alignment --kind understanding --status needs_user --needs-user --summary "<the question the user is to answer>"`).
   **Don't build until the user confirms "yes, this is what I want."** Keep
   private details out of the breakdown (committed with `.goals/`); pain points
   and desired properties stay local, and Goals writes `DISCOVERY.md` next to the
   goal's dashboard.
   **Answer or thing, and the limit.** For a goal that asks for an answer, review
   or evaluation, record `goals assess kind research` and `goals assess decision
   "<the decision that changes with the answer>"`; for a built thing, record
   `goals assess kind build`. For every goal, agree a limit with the user and
   record it: `goals assess budget --tokens <n> --hours <h> --finish
   "<condition>"`. From P2 on, the review refuses a new goal without its kind and
   limit, even when phase one was skipped.
   **Something missing?** If something the goal needs is missing (a file, data,
   access), record it before you answer, with a summary that names it:
   `goals checkpoint record <PHASE> <id> --status needs_user --needs-user --summary "<what is missing>"`.
3. **Pause + Assess the goal** (PACERS). Load the `goals:goals-plan` skill with
   the Skill tool and follow it; the old name `goals-problem-solving` now means
   `goals-plan`.
   Rephrase "$ARGUMENTS" into a specific, testable problem; ask *why* until it
   simplifies to the root. (Phases follow a fixed arc — Confirm → Inspect →
   Execute → Review; your breakdown is the plan *inside* those phases, not the
   phases themselves.) Record the goal-level breakdown so the user can trace the
   framing: `goals assess breakdown --file breakdown.json` (problem, whys,
   sub-problems). Skip only if the goal is trivial and unambiguous.
4. Run `cd <path> && goals next --agent claude` (one call, from that path) and follow the phase loop it
   prints: work only the current phase, and load the skill it names with the Skill
   tool first (`goals:goals-plan` in P2 Inspect), then record evidence with
   `goals phase evidence <PHASE> --file <evidence.json>`, run
   `goals phase verify <PHASE>` (the engine runs your checks and records the real
   results — you can't pass a check yourself), then `goals phase review <PHASE>`,
   and once it passes, `goals phase accept <PHASE>`.
   On the last phase, before you record evidence, and if the result is claims
   (research, docs): have a fresh-context reviewer read the deliverable, and check
   each of its findings against the source before you apply it. Then add an extra
   `manual` check to the same evidence file (`covers` the criterion it supports;
   `rationale` says how many findings were raised and how many you confirmed), and
   run `goals phase verify` again, because recording evidence clears earlier
   results. This is advice, not a gate.
5. Before interrupting the user, run `goals check` (or `goals brief`) and ask in
   its plain wording only if it says you're waiting on the user.

Keep going phase by phase until `goals check` reports the goal complete. Use
`/goals:check` anytime for status and `/goals:diagram` to visualize it.

**When the goal completes** (optional, recommended if it was painful, stalled, or
complex): offer to run `/goals:critique` — a retrospective that records durable
lessons to memory and surfaces cross-goal patterns. Skip it for a trivial,
first-try-clean goal.

**Keep the goal pinned.** End every turn while this goal is active with a short
pin block, so the dashboard link and status are always the last thing on screen.
Pull the values from the latest `goals check` output (re-run it if unsure — it's
read-only) and never invent them. Keep it to ~4 lines:

```
---
📌 **<goal objective>** · Phase <current>/<total> (<n> accepted)
Waiting on: <"you — <one-line ask>" or "nothing — agent is working">
Dashboard: <file:// link from goals check, click to open>   ·   Next: `goals next --agent claude`
```
