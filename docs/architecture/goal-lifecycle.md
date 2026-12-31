# Goal lifecycle: phases, gates and caps

[Back to the overview](../architecture.md)

Every goal moves through phases. A new goal gets four default phases, built by
`default_phases` in `src/goals/runtime.py`:

| Title in the code | Id | Short name |
|---|---|---|
| Confirm outcome and plan | P1 | Confirm |
| Inspect project and choose approach | P2 | Inspect |
| Execute the core change | P3 | Execute |
| Review, explain, and close | P4 | Review |

A loop design (`goals start --loop` or `goals loop activate`) can replace these
four with its own phases. Rules below that say "the first phase" mean whatever
phase comes first, not the id `P1`.

## How to read this

- A state is where the goal (or one phase) is now. An arrow is what moves it,
  labelled with the event written to the log or the command that writes it.
- Nothing here is held in memory between commands. Each command replays the
  event log into a snapshot (see [storage and events](storage-and-events.md)),
  so "the state" is always what the log says.

## 1. The goal, phase by phase

```mermaid
stateDiagram-v2
    [*] --> P1: goals start writes goal_created
    P1: P1 Confirm
    P2: P2 Inspect
    P3: P3 Execute
    P4: P4 Review
    Complete: Goal complete
    P1 --> P2: phase_accepted P1
    P2 --> P3: phase_accepted P2
    P3 --> P4: phase_accepted P3
    P4 --> Complete: phase_accepted P4
    P2 --> P1: discovery_revised
    P3 --> P1: discovery_revised
    P4 --> P1: discovery_revised
    Complete --> P1: discovery_revised
    Complete --> [*]
```

- **The current phase is computed, not stored by hand.** After each accept,
  `derive_snapshot` sets it to the earliest phase still waiting for acceptance
  (`_next_pending_phase_id` in `src/goals/storage.py`). When none is left, the
  goal's status becomes `complete`. The phase commands (evidence, verify,
  review, accept) do not refuse a later phase; the order comes from
  `goals next`, which always hands over the current phase.
- **A Discovery revision sends the goal back to the first phase.**
  `goals assess revise --reason ...` writes `discovery_revised`. On replay
  (`_apply_discovery_revision`), every phase loses its reviews, the first phase
  goes back to in progress and must be confirmed with you again, and any later
  phase that was accepted drops back to needing review. Until the first phase is
  accepted again, `revision_blocks` in `src/goals/gates.py` refuses to review or
  accept any later phase.

## 2. Inside one phase: from building to accepted

```mermaid
stateDiagram-v2
    [*] --> Building
    Building --> Recorded: goals phase evidence
    Recorded --> Verified: goals phase verify
    Verified --> Verified: verify again
    Recorded --> Review: goals phase review
    Verified --> Review: goals phase review
    state Review <<choice>>
    Review --> Passed: PASS
    Review --> Building: FAIL, under the cap
    Review --> Blocked: BLOCKED, failed reviews reached the cap
    Review --> Waiting: NEEDS_HUMAN, only the user's answer is missing
    Waiting --> Building: the user replies and the checkpoint is closed
    Blocked --> Building: only after help, the engine does not lock the phase
    Passed --> Recorded: new evidence clears the pass
    Passed --> Accepted: goals phase accept
    Accepted --> [*]
```

The stored phase status is simpler than this picture. `derive_snapshot` only
ever sets four values:

| Stored status | Set by |
|---|---|
| `pending` | the start value of every phase |
| `in_progress` | `phase_started`, or the first phase after a Discovery revision |
| `needs_review` | `phase_evidence`, or an accepted later phase after a Discovery revision |
| `accepted` | `phase_accepted` |

Review verdicts (`PASS`, `FAIL`, `BLOCKED`, `NEEDS_HUMAN`) are not a status. They
are kept in the phase's list of reviews, and two events empty that list:
recording evidence and running the checks. So a pass always belongs to the
evidence and check results that exist right now.

`PhaseStatus.BLOCKED` and the goal statuses `failed` and `paused` are defined in
`src/goals/models.py`, but no event sets them today. The goal status `blocked`
is set only by a `decision_requested` event, and no current command writes that
event; older logs may still hold one.

## The gates that move a phase

**Review** (`run_gate` in `src/goals/runtime.py`, which calls `review_phase` in
`src/goals/gates.py`) checks, in this order:

1. A Discovery revision is still open and this is not the first phase: refused
   with an error, no review is recorded.
2. From the second phase on, the goal's preconditions are run (see below).
3. A required checkpoint is not passed or waived: `NEEDS_HUMAN` when one waits
   on the user, otherwise `FAIL` (or `BLOCKED` at the cap).
4. The goal lacks something (see below), no evidence is recorded, or the evidence
   is not proven by execution: `FAIL` (or `BLOCKED`), but `NEEDS_HUMAN` when only
   the user can settle all of it (a question of another phase put to them, checks
   the rerun's time cap cut). All that applies is listed together. See
   [proof](proof.md) for the findings about evidence.
5. Otherwise `PASS`. Notes that block nothing are listed with any verdict.

**Accept** (`transition_phase(..., "accept")` in `src/goals/runtime.py`)
refuses unless all of these hold:

1. No open Discovery revision blocks this phase.
2. Every required checkpoint is passed or waived.
3. The latest review is `PASS`.
4. Every load-bearing assumption and every `--proof auto` desired property bound
   to this phase has an automated check that ran and passed. This catches one
   bound to the phase after its review passed.
5. From the second phase on, nothing the goal needs (below) has gone missing
   since that review, such as a new precondition.
6. No passing check is stale: every input it read is unchanged.
7. If this accept would finish the goal: the recorded checks of every phase pass
   when run again, none is left unrun (by the time cap, or refused in an unattended
   run) without your yes, no check of any phase has a changed input, the goal's
   preconditions pass when run again, and every accepted phase still has a passing
   review of its proof, meets item 2, and meets item 4 for its load-bearing
   assumptions (see [proof](proof.md#run-again-before-the-goal-finishes)).
   The rerun can take minutes, so the accept then judges items 1 to 6 and 8 again on
   what is on record after it, and its write is refused if anything but a user's
   message is recorded after that look. The review of the last phase does the same
   checks; `goals finish` runs the checks and the preconditions again too.
8. When `GOALS_UNATTENDED` is set and this is the first phase: a user checkpoint
   was closed on a reply the hook recorded (see below).

**A verdict is only about what it judged.** Checks and preconditions run
commands, so the evidence can change while they do. Each event that records or
runs a phase's evidence gives it a new revision, and check results, a passing
review and an accept name the revision they used. Replay ignores one that names
an older revision, and the command says to run again.

## What the goal itself must have

These rules hold for every phase after the first one (with one phase, for that
one). The first phase is where you say what you want; reviews do not enforce
phase order, so every later phase is held to them.

| Rule | Recorded with | When it fails |
|---|---|---|
| A new goal says whether it asks for an answer or a built thing | `goals assess kind research` or `build` | Review and accept refuse a goal made by `goals start`, `goals create` or `goals loop activate` |
| A research goal names the decision that changes with the answer | `goals assess kind research`, `goals assess decision` | Review and accept refuse. Calling such a goal `build` afterwards needs your yes on a `change-kind` checkpoint; it counts in full only on your reply as the Goals hook records it; on a goal no agent session has touched, a terminal yes is taken and shown as not verified |
| A budget: tokens, hours and the finishing condition | `goals assess budget` | Review and accept refuse a goal made by `goals start`, `goals create` or `goals loop activate`. A goal from before budgets, or made by `goals run`, gets a warning. A step of a live `goals run` is bounded by the run's caps: it carries `GOALS_IN_RUN` and the run holds the goal's lock. The variable alone waives nothing |
| Every precondition command succeeds | `goals assess precondition` | Review and accept refuse with "cannot decide here" and the question |
| A research goal's tasks say what they add | `goals assess breakdown --adds` | A note only |

`goals check` lists what the current phase still lacks of these, without running
anything: a precondition is shown by its last recorded result.

A command that Goals can tell always succeeds (`true`, `cmd \|\| true`;
`is_empty_check`) is refused as a precondition. That catches only some: `test -d
.`, `ls` or `(true)` are taken, so a failing precondition can still be replaced
(`--id`) by one that cannot fail. A replacement is never silent: the review and
`goals finish` list each replaced precondition (a new command or a new question
under the same id) with each earlier version's command hash, question and last
result; every earlier version that did not pass is listed.

Goals runs every precondition under `bash -o pipefail`, so a pipe fails when any
part of it fails, where a plain shell would take only the last part's exit code.
Write a precondition that cuts no part short: `test -s data.csv` or `head -1
data.csv`, not `cat data.csv \| head -1`. There `head` stops reading early, `cat`
dies of SIGPIPE (exit 141) and the pipe fails; the finding says so and how to
rewrite it. A precondition that names `pipefail` is refused, since it could only
weaken that (an accident guard, not a lock). Without `bash` on PATH no
precondition runs, and the review, the finishing accept and `goals finish` stop with
an error. A nested shell, `eval` or a script can still hide a failing part, like any
command written to always succeed.

A precondition is run by the same function as a phase check (`run_check`). Of a
run, only the id, a hash of the command, whether it passed, the exit code and a
hash of the output are kept, on the reviewed phase. A result counts only while
the precondition still has the command that produced it. The output is never stored, and neither it nor the
command goes into `.goals/`. A precondition does not count as proof of any
criterion.

**Stale proof.** `goals phase verify --input PATH` (or an `inputs` list on a
check in the evidence) stores each file's sha256 with the check, taken just
before it runs. If the file later changes or goes missing, the check no longer
counts: review and accept refuse until it is run again, and `goals check` reports
it, for accepted phases too. A file nobody declared is caught at the end instead,
when the checks are [run again](proof.md#run-again-before-the-goal-finishes).

## The failed-review cap

Without a cap, an agent could loop on review, fix, review forever. Two pieces
share one number, `GOALS_MAX_PHASE_ATTEMPTS` (default 3, read by
`resolve_max_phase_attempts` in `src/goals/runtime.py`; a missing, non-number or
zero value falls back to 3, so a typo never turns the cap off).

- **The gate** counts this phase's failed reviews in the event log since the
  phase was last accepted (`_failed_review_count`). It counts from the log
  because new evidence empties the phase's review list, which would otherwise
  reset the count every round. `PASS` and `NEEDS_HUMAN` are not failures. The
  review that would be failure number 3 (with the default cap) is recorded as
  `BLOCKED` instead of `FAIL` (`_blocked_after_cap`). A later review can still
  pass if the proof is fixed.
- **The Stop hook** (only with `GOALS_ENFORCE` set) reads the phase's current
  review list instead. It stops holding the agent in the session when the latest
  review is `BLOCKED`, or when the latest is `FAIL` and either its attempt number
  or the number of `FAIL` reviews in the list has reached the cap
  (`_circuit_breaker_tripped` in `src/goals/agent_hooks.py`). A latest `PASS`
  never trips it. See [hooks](hooks.md).

The `/goals:next` command text adds a working rule on top: when a review prints
`BLOCKED`, stop, record a checkpoint for the user, and do not retry.

## When the first phase needs your yes

The first phase is where you confirm that the goal is the right one.

- The first `goals assess pain` or `goals assess want` creates a required
  checkpoint named `alignment` of kind `understanding` on the first phase
  (`_ensure_alignment_check` in `src/goals/cli.py`). It belongs to you: the
  agent cannot close it on its own.
- The agent asks you by recording it with `--status needs_user`. That stamps
  when (and, in Claude Code, in which session) it was asked.
- To close it, the UserPromptSubmit hook must have saved one of your replies
  after the question went out (`_closing_provenance` in `src/goals/checkpoint_workflows.py`), and
  Claude Code's own transcript must not contradict it (see
  [hooks](hooks.md#a-recorded-reply-is-checked-when-it-closes-a-question)). On a
  host with no reply hook, `--unverified` closes it, and it is labelled "not
  verified" everywhere it is shown. A session the hook has saved a reply from
  (it must report its id, as Claude Code does) is refused the flag
  (`replies_reach_goals`).
- What this does not cover: if the agent records no pain point or desired
  property and no checkpoint, the first phase has no checkpoint at all, and in
  a normal run it can be accepted on its review alone. Only `GOALS_UNATTENDED`
  demands your recorded yes in every case. Recording the question is the
  agent's job; `/goals:create` and `/goals:discover` ask it to.

## `GOALS_UNATTENDED`: a run with nobody watching

Set `GOALS_UNATTENDED` to any non-empty value (read only by `unattended_run` in
`src/goals/gates.py`). Three rules get stricter:

| Rule | Normal run | With `GOALS_UNATTENDED` |
|---|---|---|
| What covers an acceptance criterion at review | an `auto` check that ran and passed, or any `manual`, `production` or `waived` entry that states why | only an `auto` check that ran and passed (`_verification_counts_as_coverage`) |
| An `auto` check whose command always succeeds (`true`, `echo ok`, `cmd \|\| true`; see `is_empty_check` in `src/goals/empty_checks.py`) | counts like any other `auto` check that ran and passed; `goals phase review`, `goals check` and `goals brief` only warn | never covers a criterion, a load-bearing assumption or a `--proof auto` property (`auto_check_proves`), and the finding names the check |
| Accepting the first phase | the usual accept rules | also needs a user checkpoint whose closing cites a reply the hook saved; one closed with `--unverified` does not count (`unattended_confirmation_blocks`) |

`goals check` uses the same flag when it previews review findings
(`analyze_goal_issues` in `src/goals/issues.py`). What it does not catch: a check
that can fail but tests nothing useful. The rule for a check that always succeeds
reads the command text only, and only the patterns in `src/goals/empty_checks.py`;
it says nothing about run time or empty output.

## Box to file and function

| Box or rule | File | Function |
|---|---|---|
| Default phases | `src/goals/runtime.py` | `default_phases` |
| Phase status changes | `src/goals/storage.py` | `derive_snapshot`, `_next_pending_phase_id` |
| Discovery revision | `src/goals/storage.py`, `src/goals/gates.py` | `_apply_discovery_revision`, `revision_blocks` |
| Review | `src/goals/runtime.py`, `src/goals/gates.py` | `run_gate`, `review_phase` |
| Accept | `src/goals/runtime.py` | `transition_phase` |
| Failed-review count and cap | `src/goals/runtime.py`, `src/goals/gates.py` | `_failed_review_count`, `resolve_max_phase_attempts`, `_blocked_after_cap` |
| Stop-hook breaker | `src/goals/agent_hooks.py` | `_circuit_breaker_tripped` |
| Alignment checkpoint | `src/goals/cli.py`, `src/goals/checkpoint_workflows.py` | `_ensure_alignment_check`, `record_checkpoint`, `_closing_provenance` |
| Checkpoint rules | `src/goals/checkpoints.py` | `phase_checkpoint_blockers`, `checkpoint_waits_on_user` |
| Unattended rules | `src/goals/gates.py` | `unattended_run`, `unattended_confirmation_blocks`, `_verification_counts_as_coverage` |
| Goal rules | `src/goals/gates.py`, `src/goals/runtime.py` | `goal_rules_apply`, `goal_findings`, `goal_notes`, `_check_preconditions`, `run_check` |
| Stale proof | `src/goals/proof_inputs.py`, `src/goals/gates.py` | `input_hashes`, `stale_reason`, `stale_proof` |
| Rerun before finishing | `src/goals/runtime.py`, `src/goals/gates.py` | `rerun_checks`, `rerun_findings` |
| Check that always succeeds | `src/goals/empty_checks.py`, `src/goals/gates.py` | `is_empty_check`, `empty_checks`, `empty_check_warnings`, `auto_check_proves` |

## Terms

- **Checkpoint**: a named point inside a phase that must be passed or waived,
  for example "the user confirmed the plan". Required checkpoints block review
  and accept.
- **Load-bearing assumption**: an assumption recorded with
  `goals assess assume ... --depends`. The phase needs an automated check that
  would fail if the assumption were false.
- **Desired property**: something you want the result to be, recorded with
  `goals assess want`. With `--proof auto` a check must prove it; with
  `--proof user` you judge it on a checkpoint.
