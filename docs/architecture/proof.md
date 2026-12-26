# Proof: evidence, verify, review, accept

[Back to the overview](../architecture.md)

The core promise of Goals is that "done" is earned, not claimed. The agent can
say what should be checked, but only the engine can say a check passed, and it
says so by running the command and reading its real exit code.

## How to read this

- The sequence diagram shows the four commands an agent runs at the end of a
  phase, in order, and what each one writes to the event log.
- The flowchart shows when one recorded check counts as proof for an
  acceptance criterion.
- A **verification** (or "check") is one entry in the evidence file: what it
  covers, its kind, and for an automated one the command to run.

## The four steps

```mermaid
sequenceDiagram
    participant Agent
    participant CLI as goals CLI
    participant RT as runtime
    participant Gate as gates.review_phase
    participant WT as goal worktree
    participant Log as events.jsonl
    Agent->>WT: write evidence-p3.json with verifications
    Agent->>CLI: goals phase evidence P3 --file evidence-p3.json
    CLI->>CLI: parse as Evidence, unknown keys rejected
    CLI->>Log: phase_evidence
    Note over Log: replay wipes any ran or passed the agent wrote, and clears reviews
    Agent->>CLI: goals phase verify P3
    CLI->>RT: verify_phase
    RT->>WT: run each auto command in a shell, 120 s limit each
    WT-->>RT: exit code and output
    RT->>WT: hash each changed file
    RT->>Log: phase_verified with ran, passed, exit_code, output hash
    Agent->>CLI: goals phase review P3
    CLI->>RT: run_gate
    RT->>Gate: review_phase with attempt number and cap
    Gate-->>RT: PASS, FAIL, BLOCKED or NEEDS_HUMAN, with findings
    RT->>Log: phase_reviewed
    Agent->>CLI: goals phase accept P3
    CLI->>RT: transition_phase accept
    RT->>Log: phase_accepted, only if every accept rule holds
```

Step by step:

1. **Evidence** (`goals phase evidence`). The agent lists changed files, notes,
   known gaps, and `verifications`. Each verification has `covers` (a criterion
   id such as `P3.C1`, an assumption id such as `A-1234`, or a desired property
   id), a `kind` (`auto`, `manual`, `production` or `waived`), and either a
   `command` (for `auto`) or a `rationale` (for the other three). The model
   rejects unknown keys. If the agent filled in `ran` or `passed`, the CLI
   prints a note and replay throws those values away
   (`derive_snapshot` in `src/goals/storage.py`). Two checks with the same
   `verification_id` are refused, here and again at verify.
2. **Verify** (`goals phase verify`). `verify_phase` in `src/goals/runtime.py`
   runs every `auto` check that has a command, in the goal's worktree, with a
   120-second limit each. It records `ran`, `passed` (exit code 0), the exit
   code, the final 600 characters printed, and a SHA-256 hash of the full
   output. A command that could not start counts as not run. It also hashes each
   file listed in `changed_files` (a verify that refuses a check, in an unattended
   run, keeps the hashes already recorded), and, just before each check runs, each of the
   check's inputs (`--input`, or an `inputs` list in the evidence). Goals' own
   records are refused as inputs, by `phase evidence` and `phase verify`: Goals
   rewrites them, so the proof would be stale at once. They are everything under
   `.agent-workflow/` except `PLAN.md` and `REVIEW.md` in a goal's folder, and
   `.goals/GOAL.md` and `.goals/goal-state.json`. A check can still read them.
   The command exits 1 when any check failed.
3. **Review** (`goals phase review`). `run_gate` counts earlier failed reviews,
   then `review_phase` in `src/goals/gates.py` returns a verdict with typed
   findings. The CLI prints each finding with a plain category from
   `src/goals/rubric.py` (gap, bug, verification miss).
4. **Accept** (`goals phase accept`). `transition_phase` re-checks the rules
   listed in [goal lifecycle](goal-lifecycle.md#the-gates-that-move-a-phase)
   and only then writes `phase_accepted`.

Recording new evidence or running the checks again both empty the phase's list
of reviews, so a pass can never ride on older proof.

**One executor.** Every command Goals runs goes through `run_check` and
`_run_check` in `src/goals/runtime.py`: a phase's checks at verify, the goal's
preconditions, and the rerun of recorded checks. So all three are held to the same
rules: in an unattended run the deny screen (`check_refusal`) refuses a command
before it starts (it counts as not run and not passed, but a check Goals already ran
on the same evidence keeps that result while its inputs and the phase's changed files
still match their hashes; a refused recheck is "not rechecked"); a
timeout stops the command's whole process tree; output that is not valid text is
decoded with replacements, never a crash. Preconditions alone run under
`bash -o pipefail` (see [goal lifecycle](goal-lifecycle.md#what-the-goal-itself-must-have)).

**No checks inside a check.** Every command the executor starts carries
`GOALS_IN_CHECK=1` in its environment. While it is set (to anything but empty),
`goals phase verify`, `goals phase review`, `goals phase accept`, `goals finish` and
`goals check --rerun` refuse at once with a plain message, so a check or
precondition that calls one of them cannot start the checks again inside
themselves. Other `goals` commands, a plain `goals check` among them, still run.
The mark only stops accidental recursion: a command can clear it. What keeps the
goal's records right is the locks (one accept and one rerun at a time per goal) and
the guarded writes, which refuse a result whose evidence changed meanwhile.

## Run again before the goal finishes

A declared input catches a change only when the agent named the file. So before a
goal can finish, Goals also runs the recorded checks again, which needs nothing
from the agent (`rerun_checks` in `src/goals/runtime.py`, the same `run_check` as
verify).

- **When.** The review of the goal's last phase, the accept that would finish the
  goal, `goals finish`, and `goals check --rerun`. A plain `goals check` runs no
  command: it is read-only and fast, and recorded checks often call it.
- **What.** Every passing `auto` check of every accepted phase, and of the phase
  being reviewed or accepted. A command that several checks share runs once.
  Manual, waived and production proof has no command and is left alone.
- **Effect.** A check that now exits non-zero or times out is marked
  `rerun_failed`: its phase is no longer accepted, its reviews are dropped, and
  the finding names the phase and check. Fix the cause, then verify, review and
  accept that phase again. A pass changes nothing.
- **Limits.** 120 seconds a check, and 600 seconds for one pass.
  `GOALS_RERUN_CAP_SECONDS` can only raise the pass's cap; a lower value, 0 or
  text is ignored with a warning. The `checks_rerun` event records the cap used
  (`cap_seconds`). A check the pass did not reach is **not rechecked**.
- **Refused.** In an unattended run, a recorded check whose command the refused
  list holds is not run again: it is **not rechecked** (listed under `refused`
  in the event), never a failure, so its phase stays accepted.
- **Not rerun.** A check that is exactly one `goals` command whose output comes
  from the goal's records (`READ_ONLY_COMMANDS`: `status`, `next`, `brief`,
  `checkpoint current`/`list`, `context show`, `lineage`, `source list`, `assess
  journey`), with only its known options, optionally piped into one `grep` that is
  given only the pattern, says something about one moment of the goal ("P2 is the
  current phase") that is false later for no fault of the work. It is listed in
  the final review, the finishing accept, `goals finish` and the `checks_rerun`
  event, and needs no yes. Anything more is run again: `goals check`, `validate`
  or `doctor` (they read the worktree), an unknown option or operand, a second
  command, `&&`, a redirection, a substitution, `uv run goals`, a read of
  `goal.json`. So is any text a shell could read differently: a new line, a `#` or
  wildcard outside quotes, a control character or any space but space and tab
  (`reads_goal_state` in `src/goals/proof_inputs.py`).
- **Your yes.** A check the time cap cut is listed and the goal can't finish until
  you accept that. The agent asks with a `not-rechecked` checkpoint on the last
  phase. Your recorded yes covers the checks listed when you were asked, as they
  were then: record the phase's evidence again and you are asked again.
- **Who can say yes.** This checkpoint and the `change-kind` one lift a rule.
  They count in full only on your reply as the Goals hook records it.
  `--unverified` is taken only on a goal no agent session has ever touched: every
  event is stamped with the session that wrote it (`host_session`), and an agent
  marker in the shell (`CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, or Codex's
  `CODEX_THREAD_ID`, `CODEX_SANDBOX`), a stamped event,
  a recorded reply or a question asked from a session all refuse it. You are
  shown the question and the exact checks, and type yes at a terminal. That is
  recorded and shown as **not verified (terminal confirmation, an accident guard,
  not proof of a person)**: a process can fake a terminal. The write checks, under
  the event log's lock, that the question and the sessions on record are still as
  they were when you were asked.
- **Which yes counts.** One replay decides both approvals (`approval_on_record` in
  `src/goals/runtime.py`). Only the latest question counts, on whatever phase: a
  new question supersedes every earlier one, and so does the goal becoming
  research again (for `change-kind`). The yes must cite a reply recorded after
  that question and not used by an earlier yes. A waived or blocked record of the
  question turns a yes into a no; a no never turns back into a yes. A change of
  kind uses its yes up.
- **Whole proof.** An accepted phase holding a check that failed or never ran, or
  with no passing review of its current proof (its checks were run again since),
  blocks the finish too (`unproven_acceptance` in `src/goals/gates.py`).
- **Keep checks true.** A check that only holds in the middle of the goal ("the
  file does not exist yet") fails here. Record one that holds at the end.
- **Kept.** The `checks_rerun` event holds, per check, its id and phase, the
  evidence revision, passed, the exit code and a hash of the output. No output
  and no command.
- One pass at a time per goal (a lock in the goal's folder), so a check that asks
  for a rerun cannot recurse.
- One accept of a goal runs at a time (a second is refused until it ends), so the
  accept that finishes the goal knows it does, and is written only after its rerun
  passed. A crash in between leaves the goal unfinished.

## What the review looks for

`_evidence_findings` in `src/goals/gates.py` returns one finding per problem.
The phase passes only when the list is empty.

| Finding (`GateFactType`) | When |
|---|---|
| `no_evidence` | nothing recorded for the phase |
| `acceptance_not_met` | the evidence lists criteria as not met |
| `ambiguous` | the evidence lists criteria as ambiguous |
| `verification_unrunnable` | a check of kind `auto` lacks a command, or another kind lacks a rationale |
| `check_failed` | a check of kind `auto` was run and exited non-zero |
| `no_passing_check` | no check counts as proof at all (and none failed) |
| `criterion_unverified` | an acceptance criterion has no check that counts as proof |
| `missing_falsifier` | a load-bearing assumption or a `--proof auto` desired property bound to this phase has no `auto` check covering its id that ran and passed (unattended, one that always succeeds does not count); where the goal finishes, also such an assumption of an accepted phase |
| `stale_proof` | a passing check's input changed, is missing or cannot be read since it ran, or the check failed when it was run again; it counts for nothing until it is verified again |
| `not_rechecked` | the last phase's review or accept: the rerun's time cap left checks unrun and you have not accepted that |
| `open_checkpoint` | where the goal finishes: a required checkpoint of an accepted phase is not passed or waived |

`review_phase` can add four findings about the goal itself, not its evidence:
`no_kind`, `no_decision`, `no_budget` and `precondition_failed` (see
[goal lifecycle](goal-lifecycle.md#what-the-goal-itself-must-have)). These four,
`stale_proof`, `not_rechecked` and `open_checkpoint` are saved under `added_findings`, not `findings`: an older
Goals refuses a type it does not know there, but drops a field it does not know.

## When does a check count as proof?

```mermaid
flowchart TB
    v["One verification<br/>covers P3.C1"]
    kind{"kind?"}
    ran{"ran and passed<br/>in phase_verified?"}
    state{"only asks Goals<br/>about the goal?"}
    empty{"GOALS_UNATTENDED set and<br/>the command always succeeds?"}
    unatt{"GOALS_UNATTENDED set?"}
    why{"has a rationale?"}
    yes["Counts for the criterion"]
    no["Does not count"]
    v --> kind
    kind -->|"auto"| ran
    ran -->|"yes"| state
    ran -->|"no"| no
    state -->|"yes"| no
    state -->|"no"| empty
    empty -->|"yes"| no
    empty -->|"no"| yes
    kind -->|"manual, production, waived"| unatt
    unatt -->|"yes"| no
    unatt -->|"no"| why
    why -->|"yes"| yes
    why -->|"no"| no
```

For a load-bearing assumption or a `--proof auto` desired property only the
`auto` branch ever counts, and under `GOALS_UNATTENDED` the same "always succeeds"
test applies to it (`auto_check_proves` in `src/goals/gates.py`). `covers` must equal the criterion id, or the exact
criterion text (an older form still accepted by `criterion_cover_aliases` in
`src/goals/criteria.py`).

A check that only asks Goals about the goal (`reads_goal_state`, described under
[run again](#run-again-before-the-goal-finishes)) never counts, in any mode: it
says nothing about the work and is not run again at the end. So it can stand beside
a proof, never be the only one, and the finding says which check was left out.

What the engine does not judge: whether a check is a good test. It does read the
command text for a check that can never fail: `true`, `:`, `exit 0`, `echo` or
`printf` alone, `test 1`, `[ 1 ]`, any of these joined with `;`, `&&` or `||`, any
command whose last part always exits 0 (`pytest || true`, `pytest; true`,
`pytest; echo done`), or a chain an earlier part already decided (`true || false`;
`is_empty_check` in `src/goals/empty_checks.py`). An earlier `exit 1`, or a
failing step under `set -e`, keeps it from being flagged, also when it follows a
lone `&`. Nothing after an `exit 0`
that always runs is read. It is computed when read
and never stored. Under `GOALS_UNATTENDED` such a check does not cover a
criterion, a load-bearing assumption or a `--proof auto` property, and the finding
names it. In a normal run it still counts, and the review and accept output, `goals
check` and `goals brief` warn about it. A pipe, a redirect or `$(...)` keeps a
command from being flagged, unless it exits 0 whatever that part does, and
nothing here looks at run time or empty output.
The `goals-test` skill exists to make agents write checks that fail when the work
is wrong (see [skills](skills.md)).

## Where the proof shows up

- `goals check`, `goals brief`, `goals finish` and the dashboard each show one
  line such as `Checks: 18 run by the engine, 1 by hand (P4.C3), 0 waived`
  (`render_proof_line` in `src/goals/proof_summary.py`). It is for display
  only; no gate reads it.
- A check that always succeeds is warned about in the output of `goals phase
  review` and `goals phase accept`, in `goals check` (an advisory issue), and in
  `goals brief` (under "Progress and Proof"). The warning never blocks a normal run.
- `goals lineage --phase P3` walks the cause links from accept back to review,
  verify and evidence (`build_phase_lineage` in `src/goals/audit.py`).
- `goals validate --strict` also checks that the hashes of changed files still
  match (`build_audit_report` in `src/goals/audit.py`).

## Box to file and function

| Box | File | Function |
|---|---|---|
| Evidence command | `src/goals/cli.py` | `phase_evidence`, `_load_json_model` |
| Record evidence | `src/goals/phase_workflows.py` | `record_phase_evidence` |
| Evidence shape | `src/goals/models.py` | `Evidence`, `Verification`, `EvidenceArtifact` |
| Stale proof | `src/goals/proof_inputs.py`, `src/goals/gates.py` | `input_hashes`, `stale_reason`, `stale_proof` |
| Run the checks | `src/goals/runtime.py` | `verify_phase`, `_hash_evidence_artifacts` |
| Run them again | `src/goals/runtime.py`, `src/goals/gates.py`, `src/goals/storage.py` | `rerun_checks`, `accepted_unrechecked`, `rerun_findings`, `unproven_acceptance`, `_apply_rerun` |
| Review | `src/goals/runtime.py`, `src/goals/gates.py` | `run_gate`, `review_phase`, `_evidence_findings`, `_criterion_coverage_findings` |
| Plain categories | `src/goals/rubric.py` | `category_for` |
| Accept | `src/goals/runtime.py` | `transition_phase` |
| Proof line | `src/goals/proof_summary.py` | `render_proof_line` |
| Check that always succeeds | `src/goals/empty_checks.py`, `src/goals/gates.py` | `is_empty_check`, `empty_checks`, `empty_check_warnings`, `auto_check_proves` |
| Evidence template in the prompt | `src/goals/mode_a.py` | `build_mode_a_plan` |
