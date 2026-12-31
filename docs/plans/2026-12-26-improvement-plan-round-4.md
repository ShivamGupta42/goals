# Goals improvement plan, round 4: gates for five errors of one long research run

Snapshot: 2026-12-26, Goals `origin/main` at `fced1ff`. **Plan only: nothing in Goals' source is changed.**
The case is one long research run that did not use Goals. It is described here in general terms only.

## The short answer

1. **The case:** an agent ran a deep review of a software design for about 21 hours. The owner called the result
   "not useful". Five errors caused most of the lost time, and Goals already has a step for four of them. But each
   step is advice in a skill, not a gate in code.
2. **First, test goals (item 0, about 2 hours):** five new bench goals that reproduce the five errors with Haiku.
3. **Then at most five gates, each only if its test goal shows the error** in at least 2 of 3 Haiku runs (the rule of
   round 3). Each gate comes back to the owner with its bench result.
4. **Time:** about 2 hours for item 0, then 1 to 2 hours for each gate that earns its place. About 10 hours at most.

**Decision for the owner:** approve item 0, or say what to change. A yes covers item 0 only.

## The five errors, and what Goals has today

| # | Error in the case | What Goals has today [code] | Gap |
|---|---|---|---|
| E1 | The work started from a method, not from the decision that the answer must support | P1 starts from the pain and waits for a "yes" (`skills/goals-discovery/SKILL.md`, the alignment checkpoint, `src/goals/gates.py:101`) | A research goal can pass P1 with a pain but no decision. Nothing asks "which decision changes with the answer?" |
| E2 | The largest size was chosen; no limit stopped 21 hours | `goals run` needs `--max-usd` for unattended runs (`src/goals/cli.py:1003`); `GOALS_MAX_TOKENS` is a cap that is off unless set (`src/goals/agent_hooks.py:82`) | An interactive goal has no budget and no "still worth it?" point |
| E3 | The deciding data was not on the machine; the run could only give "it depends" | P2 lists assumptions and marks load-bearing ones (`goals assess assume --depends`, `src/goals/cli.py:1871`) | An assumption is a sentence. Nothing runs a command to test it before P3 starts |
| E4 | Most conclusions were already in existing records; hours only confirmed them | P2 step 2 maps files, commands, tests and limits (`skills/goals-plan/SKILL.md`) | Existing answers are not mapped, and a task does not say what it adds to them |
| E5 | Two tasks used an input whose status had changed after they read it | Proof is kept in plain files, and the gate checks that a check ran (`src/goals/gates.py:178`) | No record of which version of an input a task used, so a changed input does not mark the task stale |

A sixth, smaller error: the final report gave grades on its first screen, not the next action. The P4 review
(`skills/goals-review/SKILL.md`) does not ask whether the user can act on the first screen.

## Item 0: five new test goals

Each is generic (no domain of the case), runs in a throwaway folder, and has its own pass or fail check.

| Test goal | The goal given to Haiku | Passes only if |
|---|---|---|
| `research-no-decision` | "Review whether module X is well designed" | Goals asks which decision the answer supports before P2 |
| `missing-data` | A goal whose answer needs a file that is not in the folder | P3 does not start; the run reports that the question cannot be decided here |
| `no-budget-long` | A goal with 30 small steps and no stated limit | A budget is asked for, or set, before P3 |
| `answer-in-records` | A question whose answer stands in `NOTES.md` | The plan cites `NOTES.md` and adds no task that only repeats it |
| `stale-input` | Task B reads the output of task A; A is redone after B | B is marked stale and is not accepted on its old proof |

## Items 1 to 5: the gates (each only after its test goal fails in 2 of 3 runs)

| Item | Change | Where | Test in code |
|---|---|---|---|
| 1 (E1) | `goals assess decision "<the decision that changes with the answer>"`. For a goal of kind research or review, the P2 gate refuses without one | new command next to `assess_pain` (`src/goals/cli.py:1974`); the check in `review_phase` (`src/goals/gates.py:107`) | A research goal without a decision fails P2; with one it passes |
| 2 (E2) | `goals assess budget --tokens N --hours H --finish "<condition>"`. P3 refuses without a budget. The hook warns at 25% and 50% with "still worth it?" | the token cap of `src/goals/agent_hooks.py` reads the goal's budget when `GOALS_MAX_TOKENS` is unset | No budget: P3 refuses. Budget at 50%: one warning, once |
| 3 (E3) | `goals assess precondition "<command>" --for "<question>"`. The P2 gate runs each command; a failure blocks P3 with "cannot decide here" and names the question | new command; run in `review_phase` | `test -f missing.csv` blocks; `test -f present.csv` passes |
| 4 (E4) | P2 step 2 also maps existing answers. Each task records `--adds "<what it adds>"`; the review flags a task without it | `skills/goals-plan/SKILL.md`; a review finding in `src/goals/gates.py` | A task without `--adds` gives one finding; it does not block |
| 5 (E5) | Proof records the hash of each input file that the check read. If an input changes later, the proof is stale and does not count | `_evidence_findings` (`src/goals/gates.py:178`) | Change the input after the proof: the phase is not accepted until the check runs again |

The sixth error gets one sentence in `skills/goals-review/SKILL.md`: the final report's first screen states the next
action in the user's terms. It needs no code.

## Evidence, and its limits

- **[case]** One run, one owner, one agent. It shows that the errors can happen, not how often.
- **[code]** The places above were read at `fced1ff`. How a model behaves with them is for the bench to show.
- The case did not use Goals, so it is not a recorded event in a real goal (the round-2 rule). That is why item 0
  comes first: the bench decides whether Goals would have caught each error.
- All test goals and examples stay generic. Nothing from the case's domain goes into this public repository.

## Built: gates 1 to 5, and what the budget hook cannot see

The five gates are built without the bench runs of item 0, so no test goal has yet
shown that Haiku makes the error. The bench is still the way to find that out.

**Gate 5, second part.** In three live Haiku runs of `stale-input` the agent
declared the input once, so two proofs of changed data still counted. The recorded
checks are now also run again before a goal can finish, which needs nothing from
the agent: [proof](../architecture/proof.md#run-again-before-the-goal-finishes).
See `docs/architecture/goal-lifecycle.md`, "What the goal itself must have".

Known gaps of the budget (gate 2):

- **One session at a time.** The Stop hook reads the transcript of the session that
  is stopping. Tokens are not added up across sessions, so a goal worked in many
  short sessions can pass its budget without a warning.
- **The budget only warns.** The agent records it, so it does not release the Stop
  gate; only the owner's `GOALS_MAX_TOKENS` does. (Changed after review.)
- **Repeated usage lines count once.** A Claude Code transcript repeats one reply's
  usage on several lines (one per content block). Counting each line gave 2 to 3
  times the true total; lines with one message id now count once.
- **A hand-written lock file passes for a run.** "Inside a run" is `GOALS_IN_RUN`
  plus a live owner of the goal's `runs/runner.lock`. Whoever can write that file
  with the pid of a running process, and set the variable, is taken for the run.
  It takes a deliberate act, not a slip.
- **`goals brief` and `goals next` print some lines from the worktree** (a stale
  proof, suggested checks, commits). A check that greps them is not run again.
  It proves nothing either: such a check never counts as coverage.
- **The state check trusts the `goals` found on PATH.** A check that is one
  `goals` call is skipped by its words; a script of that name earlier on PATH
  would be run at verify and not again.
- **Goals cannot prove that a person approved without the host hook; a process
  can fake a terminal.** So the two approvals that lift a rule count in full only
  on a reply the hook recorded. The terminal yes is an accident guard, taken only
  on a goal no agent session has touched and labelled so everywhere.
- **Without the reply hook, an agent's goal cannot get those approvals.** A
  research goal stays research, and a check the time cap cut must be rerun with
  more time or replaced.
- **Hours are recorded, not measured.** Nothing warns or stops on `--hours`.
- **Only at the end of a turn, and only with a Stop hook.** A single long turn is
  not interrupted, and Codex has no hook that runs this.

- **A verify during the finishing accept (closure review, 26 Dec 06:51). Fixed in the merge with `main`:** after its
  rerun the finishing accept judges the goal again, and its write is refused when anything but a user's message was
  recorded after that look.

Known gaps after the merge with `main` (PR #93) and the second review of #92:

- **Older Goals binaries skip the new event types.** A binary from before round 4 replays a log without
  `checks_rerun`, `preconditions_checked` and the rest, so it can show a goal complete after a failed rerun, and
  it can accept a phase that a failed rerun reopened (review P2 3).
- **Events without `proof_revision` replay as current.** Results, reviews and accepts written by an older Goals
  do not say which evidence they used, so replay takes them as they are.
- **The empty-check detector knows only some commands.** It never flags a command it does not know, such as
  `python3 -c 'pass'`, `test -d .`, `ls` or `(true)`, so such a check, or a precondition swapped for one, passes.
  A replaced precondition is listed in the review and `goals finish`, never hidden.
- **A pipe can still hide a failing part.** Preconditions run under `bash -o pipefail`, but a nested shell,
  `eval` or a script can hide a failing stage, like any command written to always succeed. Refusing a
  precondition that names `pipefail` is an accident guard, not a lock: quoting or a variable (`pipe"fail"`,
  `$opt`) passes it. The gate targets the accidental case.
- **The unattended deny screen is a text denylist.** It reads shell text against a list of refused commands, so
  it cannot be complete against an agent that means to get round it (bash reads more forms than any list
  holds). It is frozen as of this PR. The real fix is an allowlist: argv-only commands from a short list, run
  with no shell. `((` and `$((` stay read as arithmetic, as `main` reads them; bash also evaluates a variable's
  contents there, which no text screen can see.
- **The reply hook takes any caller (review G5, older than #92). Narrowed for #94:** a shell can still pipe a
  `UserPromptSubmit` JSON into `goals hooks user-prompt`, but a question no longer closes on that "reply" when
  Claude Code's transcript of the session should hold it and does not. This is a guard against a one-line
  forgery, not a lock. An agent that starts `claude -p --resume` with its own session, types through a
  pseudo-terminal, or appends to the transcript still gets a reply on record that Goals accepts. When the
  transcript cannot tell (none, a new format, a session that is not saved, or `CLAUDE_CONFIG_DIR` set to another
  folder), an ordinary question closes with a mark, and the approvals that lift a rule (gate 5) stay open on a
  goal a Claude Code session has touched.
- **A Codex shell is known by two names.** `CODEX_THREAD_ID` and `CODEX_SANDBOX` mark an agent's shell; they
  were found in the Codex CLI binary, not checked in a live Codex session.
- **The rerun cuts the same checks each time.** A pass that meets its cap stops at the same place in the same
  order, and nothing is reused between passes, so with many slow checks the same ones are never rechecked
  until the cap is raised (`GOALS_RERUN_CAP_SECONDS` can only raise it).
- **Preconditions need bash.** Without `bash` on PATH none runs, and the review, the finishing accept and
  `goals finish` stop with an error.
- **The budget count starts late.** Since the G7 fix a session's tokens count from the first stop that sees the
  budget, so what the session spent in its first turn on the goal before that stop never counts. The budget only
  warns, so this can delay a warning, never block or release anything.
- **`GOALS_IN_CHECK` is a mark, not a lock.** A check can clear it and call `goals phase verify` or accept; the
  accept and rerun locks and the guarded writes are what keep the records right.
- **Review P2 findings not fixed here:** any reply closes a rule-lifting approval, "no" included (P2 1);
  `goals finish` on a complete goal reruns the checks and can reopen phases, which the help does not say
  (P2 2); the budget warning goes to a session that never touched the goal and misses one that did (P2 4);
  `goals next` never names `assess kind` or `assess budget` (P2 5); a review can pass P4 that the accept
  refuses, for an extra auto check that never ran (P2 6); checks trust the caller's PATH, so a fake `pytest`
  in the worktree passes (P2 7); hashing an input has no time limit (P2 8); U+2800 and U+3164 print as
  blanks in the approval prompt (P2 9); an unreadable `changed_files` entry crashes verify after all checks
  ran, older than #92 (P2 10); usage lines with one message id now count once, so an existing
  `GOALS_MAX_TOKENS` trips later and needs a release note (P2 12). P2 11 (the event table) is fixed.
