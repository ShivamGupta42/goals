---
description: Phase one — understand what the user really wants (pain, desired feel, unknowns) and get a plain-English "yes" before building.
---

Run the **goals-discovery** skill on the active goal. This is the *first* step of
a goal — do it right after `goals start` and **before** Assess
(`goals-plan`). It exists so the rest of the run is aligned: it's
cheaper to fix a misunderstanding now than after it's built.

1. Confirm there's an active goal: `goals check`. If the goal is trivial and
   unambiguous (a typo, a one-line tweak), say so and skip straight to building —
   Discovery is for open-ended or non-technical work where "what they asked for"
   and "what they want" might differ.
2. Record each question as a checkpoint before you ask it (one asked before the
   final yes gets its own id, `question-1`). Follow the **goals-discovery** SKILL.md flow: start from the user's **pain and
   friction** (not features), draw out the **properties and feel** of a good
   outcome, **name what you don't yet understand** instead of assuming it, reflect
   their goal back in plain English, then lay out the approach with **honest
   pros/cons a non-technical person can weigh** (including doing nothing).
3. Capture it durably as you go, exactly as SKILL.md shows. If the goal asks for
   an answer, review or evaluation rather than a built thing, record
   `goals assess kind research` and `goals assess decision "<the decision that
   changes with the answer>"`; otherwise `goals assess kind build`. Before anything is built, record the limit the user
   agrees to: `goals assess budget --tokens <n> --hours <h> --finish "<condition>"`
   (a new goal cannot pass the P2 review without it). Record pain points via
   `goals assess pain`; each desired property via `goals assess want` with how it's
   proven (measurable → `--proof auto --phase P3`; a feel only the user can judge →
   `--proof user`, checked on the last phase — never bind one to P1, where nothing
   is built to check yet); the rephrased problem and open unknowns as open questions
   via `goals assess breakdown`; your recommended approach via
   `goals decision record --by agent --phase P1`; and the alignment question as an
   `understanding` checkpoint that needs the user
   (`goals checkpoint record P1 alignment --kind understanding --status needs_user --needs-user --summary "<the question the user is to answer>"`).
   Keep private details (health, family, money, names) out of the breakdown (copied
   into the committable `.goals/` spec); pain points and desired properties stay on
   this goal. Goals writes `DISCOVERY.md` next to the goal's dashboard for you (kept
   out of git).
4. **Get an explicit yes before building.** Ask plainly: *"Here's what I
   understand and how I'd approach it — is this what you want to build?"* When the
   user confirms, flip the checkpoint to `passed` (Goals cites their recorded reply;
   `--unverified` only on a host without the Goals hook), record their choice with
   `goals decision record --by user --phase P1 --private`, and continue to Assess. If they
   correct you, fold it in and re-ask — a "no" here is the most valuable feedback
   in the whole run.

End by showing the user: what you understood (their pain → desired feel), what
you still don't know, the approach with its pros/cons, and the one question that
needs their yes before any building starts.
