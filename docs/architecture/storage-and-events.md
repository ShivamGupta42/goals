# Storage and events: what is on disk

[Back to the overview](../architecture.md)

Goals keeps one fact store per goal: an **append-only event log**. Everything
else on disk is rebuilt from it. If a derived file is lost or edited by hand,
the next command rewrites it from the log.

## How to read this

- The first diagram is a map of folders and files. Bold-looking labels are
  folders; the rest are files.
- The second diagram shows what happens, in order, when one event is written.
- "Derived" means "computed from the event log". A derived file is never the
  source of truth.

## What lives where

```mermaid
flowchart TB
    subgraph worktree["Goal folder: a worktree, or the repo itself"]
        subgraph local[".agent-workflow/goals/ID/ (local, git-ignored)"]
            events["events.jsonl<br/>the record, append-only"]
            snap["goal.json<br/>snapshot, derived"]
            handoff["HANDOFF.md, handoff-head.json<br/>derived"]
            discovery["DISCOVERY.md<br/>derived, when Discovery records exist"]
            dash["dashboard.html, architecture.md<br/>derived on next, check, view"]
            evidence["evidence-p3.json<br/>written by the agent"]
        end
        subgraph portable[".goals/ (meant to be committed)"]
            goalmd["GOAL.md, goal-state.json<br/>derived, raw check output left out"]
            loopfiles["loop-design.json and preview<br/>when a loop design is used"]
        end
        selfevo[".agent-workflow/self-evolution/memory.json<br/>project friction notes"]
    end
    subgraph home["Your home folder"]
        user["~/.goals/user/<br/>preferences.md, observations.md"]
    end
    events --> snap
    events --> handoff
    events --> discovery
    events --> dash
    events --> goalmd
```

- **`events.jsonl`** holds one JSON event per line. Lines are only ever added:
  `EventStore.append` leaves each earlier line exactly as it was, even ones this
  version of Goals cannot read, so an older Goals never deletes a newer one's
  history.
- **`goal.json`** is the snapshot: the whole goal state (phases, evidence,
  reviews, checkpoints, decisions) as of the last event. It is written next to
  the log on every append, but commands rebuild their view by replaying the log
  (`EventStore.snapshot`). `goals repair` rewrites it from the log.
- **`HANDOFF.md`** is a short note for the next session, under 3,000
  characters: where the last session stopped, the last 5 events, why the latest
  review failed, the latest evidence, open questions. `handoff-head.json` keeps
  the git commit at the last record, so `goals next` can list commits made
  since. Details in `docs/subsystems.md`.
- **`DISCOVERY.md`** is what you said you want (pain points, desired
  properties), written once the goal has Discovery records.
- **`dashboard.html`** and the goal's own **`architecture.md`** are rewritten by
  `goals next`, `goals check`, `goals view` and `goals start`, not on every
  event.
- **`evidence-<phase>.json`** is a file the agent writes; `goals next` suggests
  the name. Goals only reads it when you run `goals phase evidence`, and from
  then on the copy in the log is what counts.
- **`.goals/GOAL.md` and `.goals/goal-state.json`** are the portable spec:
  meant to be committed and read by any agent. Raw check output is left out, and
  the goal's folder, the base repo and the home folder are replaced in check
  commands, rationales, checks run, artifact paths and errors, and tool details
  and fallbacks. Check commands, notes and other text are otherwise written as
  recorded, so a secret typed into one would be exported.
  `goals loop build` and `goals loop import` also write their loop design files
  into `.goals/` by default.
- **Self-evolution memory** (`.agent-workflow/self-evolution/memory.json`)
  holds friction notes recorded with `goals memory record`. It is per repo and
  git-ignored.
- **`~/.goals/user/`** is private memory about you, shared by all your
  projects. See [decisions and memory](decisions-and-memory.md).

## What happens when one event is written

Most commands that change a goal call `append_event` in `src/goals/runtime.py`.

```mermaid
sequenceDiagram
    participant Cmd as A CLI command
    participant RT as runtime.append_event
    participant ES as storage.EventStore
    participant Log as events.jsonl and goal.json
    participant Out as .goals, DISCOVERY.md, HANDOFF.md
    Cmd->>RT: Event(event_type, payload)
    RT->>ES: append(event)
    ES->>ES: take the file lock events.jsonl.lock
    ES->>Log: read every line
    ES->>ES: fill trace_id and caused_by
    ES->>ES: derive_snapshot(old events + new one)
    ES->>Log: write events.jsonl (old lines kept), then goal.json
    ES->>ES: release the lock
    RT->>ES: snapshot() replays the log
    RT->>Out: projections.refresh_portable_export writes .goals
    RT->>Out: discovery_notes.refresh_discovery_notes
    RT->>Out: refresh_handoff_quietly rebuilds HANDOFF.md
```

- **The lock** is a file created with "fail if it exists"
  (`lock_file` in `src/goals/storage.py`). On macOS and Linux a lock left by a
  process that died is removed; a live one is waited on for up to 5 seconds. The
  removal happens under a second file, `events.jsonl.lock.takeover`, which you
  remove by hand if a process died while holding it. An older Goals does not
  use that second file, so two versions that write one goal at the same time
  can still both take the lock after a process died.
- **Writes are atomic**: each file is written to a temporary file and moved into
  place (`atomic_write_text`), so a crash never leaves half a file.
- **Cause links**: `_with_causality` fills `caused_by` with the event that most
  likely caused this one (verify is caused by evidence, review by verify, accept
  by review). `goals lineage` walks these links.
- **Who wrote it**: the store stamps `host_session` with the agent session's id
  (or `agent` when the shell is only marked as one). A goal any session has
  touched takes no terminal approval (see [proof](proof.md#run-again-before-the-goal-finishes)).
- **Guarded writes**: `append(event, guard=...)` checks the log under the same
  lock as the write, so what the guard saw still holds when the event lands.
- **`HANDOFF.md` never fails the command.** The event is already saved, so a
  failure while rebuilding `HANDOFF.md` is swallowed. A failure while writing
  `.goals/` or `DISCOVERY.md` does surface as an error.
- **One exception**: the reply hook calls `EventStore.append` directly and then
  rebuilds only `HANDOFF.md`. It skips the `.goals/` and `DISCOVERY.md` refresh
  and does not move the commit that `goals next` counts from.

## Event types

All 26 types are in `EventType` in `src/goals/models.py`. New types are added at
the end, and a type this version does not know is skipped on replay, so an
older Goals can still open a newer goal.

| Event | Written by | What replay does with it |
|---|---|---|
| `goal_created` | `runtime.create_goal` | Holds the starting snapshot; must be the first line |
| `phase_started` | `runtime.transition_phase` (start) | Phase becomes in progress and current |
| `phase_evidence` | `phase_workflows.record_phase_evidence` | Stores evidence, wipes any agent-set check results, status becomes needs review, reviews cleared |
| `phase_verified` | `runtime.verify_phase` | Writes real `ran`, `passed`, exit code, output hash and input hashes onto each check; hashes changed files; reviews cleared. If an older log holds several results under one id, one that did not pass wins. Ignored if the evidence was replaced while the checks ran; a `PASS` review or an accept of replaced evidence is ignored the same way |
| `phase_reviewed` | `runtime.run_gate` | Appends the gate result to the phase's reviews |
| `phase_accepted` | `runtime.transition_phase` (accept) | Phase accepted; current phase moves on; goal complete when none is left |
| `phase_checkpoint_recorded` | `checkpoint_workflows.record_checkpoint`, `waive_checkpoint` | Adds or replaces a checkpoint; notes which reply it cites |
| `user_message_recorded` | `agent_hooks.record_user_prompt` (the reply hook) | Adds your reply, once per message id |
| `decision_recorded` | `decision_workflows.record_decision` | Adds a judgement record (question, choice, who decided) |
| `decision_requested` | no current writer | Adds a decision; a blocking one sets the goal to blocked |
| `assumption_recorded` | `goals assess assume` in `cli.py` | Adds or replaces an assumption |
| `breakdown_recorded` | `goals assess breakdown` in `cli.py` | Adds or replaces a problem breakdown |
| `pain_point_recorded` | `goals assess pain` in `cli.py` | Adds or replaces a pain point |
| `desired_property_recorded` | `goals assess want` in `cli.py` | Adds or replaces a desired property |
| `discovery_revised` | `goals assess revise` in `cli.py` | Supersedes Discovery records and sends the goal back to the first phase |
| `architecture_updated` | `goals architecture update` in `cli.py` | Replaces the goal's architecture map |
| `source_recorded` | `source_workflows.record_source` | Adds a source and its claims |
| `tool_health_recorded` | `tools.record_tool_health` | Replaces the tool-health list |
| `learning_captured` | no current writer | Adds a learning (older logs) |
| `session_note_recorded` | `handoff.record_session_note` (`goals note`) | Nothing in the snapshot; `HANDOFF.md` and `goals next` read the latest note from the log |
| `goal_kind_recorded` | `goals assess kind` in `cli.py` | Sets the goal to `research` or `build` |
| `decision_at_stake_recorded` | `goals assess decision` in `cli.py` | Sets the decision the answer supports |
| `budget_recorded` | `goals assess budget` in `cli.py` | Sets or replaces the budget |
| `precondition_recorded` | `goals assess precondition` in `cli.py` | Adds or replaces a precondition |
| `preconditions_checked` | `runtime.run_gate`; `runtime.rerun_checks` for the accept that finishes the goal and `goals finish` (on the last phase) | Sets the phase's precondition results: id, command hash, passed, exit code and output hash only |
| `checks_rerun` | `runtime.rerun_checks` (final review, finishing accept, `goals finish`, `goals check --rerun`) | A check that failed when run again is marked `rerun_failed`: its phase is no longer accepted and its reviews are dropped. Results, the checks not rechecked (time cap, or `refused` in an unattended run), the checks only about the goal's state and the cap used (`cap_seconds`); hashes only, never a command or its output |

## How the state, the handoff and the brief are rebuilt

| View | Rebuilt by | When | Stored? |
|---|---|---|---|
| Goal state (snapshot) | `derive_snapshot` in `src/goals/storage.py` | every command that reads the goal | `goal.json` is a cache of it |
| `HANDOFF.md` | `refresh_handoff` / `render_handoff_markdown` in `src/goals/handoff.py` | after every event | yes, local |
| Session-start excerpt | `handoff_excerpt` in `src/goals/handoff.py` | each session start; reads the file only | no |
| "Where we left off" | `left_off_lines` in `src/goals/handoff.py` | each `goals next`; runs git | no |
| Brief | `build_goal_brief` in `src/goals/brief.py` | each `goals brief`, `goals check`, dashboard, Stop hook | no, always computed |
| Portable spec | `export_snapshot` in `src/goals/portability.py` | after every `append_event`, and `goals export` | yes, `.goals/` |
| Dashboard | `emit_dashboard_for_snapshot` in `src/goals/projections.py` | `goals start`, `goals next`, `goals check`, `goals view` | yes, local |

## Box to file and function

| Box | File | Function |
|---|---|---|
| Event log, snapshot file, lock | `src/goals/storage.py` | `EventStore.append`, `EventStore.snapshot`, `lock_file`, `atomic_write_text` |
| Replay | `src/goals/storage.py` | `derive_snapshot`, `_drop_unknown_fields` |
| Append and refresh | `src/goals/runtime.py` | `append_event`, `refresh_handoff_quietly` |
| Finding the goal folder | `src/goals/runtime.py` | `active_goal_dir`, `load_active_snapshot` |
| `.goals/` export | `src/goals/projections.py`, `src/goals/portability.py` | `refresh_portable_export`, `export_snapshot` |
| `DISCOVERY.md` | `src/goals/discovery_notes.py` | `refresh_discovery_notes` |
| `HANDOFF.md` | `src/goals/handoff.py` | `refresh_handoff`, `render_handoff_markdown` |
| Dashboard and goal map | `src/goals/projections.py` | `emit_dashboard_for_snapshot`, `emit_architecture_for_snapshot` |
| Git ignore rules | `src/goals/runtime.py` | `write_workflow_gitignore` |
| Event types | `src/goals/models.py` | `EventType`, `Event` |

## Terms

- **Append-only**: lines are added, never changed or removed.
- **Replay**: reading every event from the first and applying each in order to
  rebuild the current state.
- **Snapshot**: the state you get after replaying all events.
