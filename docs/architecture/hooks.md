# Hooks: SessionStart, UserPromptSubmit and Stop

[Back to the overview](../architecture.md)

A hook is a command the agent tool runs at a fixed moment. Goals uses three,
all declared in `hooks/hooks.json`. Each runs
`scripts/plugin-bootstrap.sh hooks <name>`, which installs the CLI on first use
and then runs `goals hooks session-start`, `goals hooks user-prompt` or
`goals hooks stop`. The logic for all three is in `src/goals/agent_hooks.py`.

Two rules hold for every hook:

- **Fail open.** Any error means "do nothing": no context added, no reply
  recorded, the stop allowed. The bootstrap script also exits 0 for hooks, so
  an old or broken CLI can never block your prompt.
- **No model calls.** Each hook reads files and decides with plain code.

## How to read this

These are sequence diagrams. Time runs downward. Each column is a program or a
file; each arrow is a call, a read or a write. `alt` boxes show branches.

## 1. SessionStart: tell the agent which goal it is in

Runs whenever Claude Code fires SessionStart (the hook has no filter, so that
includes a new session, a resume, `/clear` and a compaction). It adds a short
block to the conversation: the goal, its current phase, the top of
`HANDOFF.md`, and what to do next.

```mermaid
sequenceDiagram
    participant CC as Claude Code
    participant CLI as goals hooks session-start
    participant AH as agent_hooks.session_start_payload
    participant Own as this folder's goal
    participant Other as other worktrees
    participant HF as HANDOFF.md
    CC->>CLI: run the hook
    CLI->>AH: session_start_payload(cwd)
    AH->>Own: load_active_snapshot
    alt own goal is active or blocked
        AH->>AH: render_context_block plus Waiting on and Next lines
        AH->>HF: handoff_excerpt, read only
    else no goal here, or it is finished
        AH->>Other: list git worktrees, replay each goal
        alt exactly one goal in progress
            AH->>AH: the same block, naming that goal's folder
            AH->>HF: handoff_excerpt
        else several in progress
            AH->>AH: list up to 5 and ask which one
        else none
            AH-->>CLI: this folder's finished goal block, or nothing if there is no goal
        end
    end
    AH-->>CLI: JSON with hookSpecificOutput.additionalContext
    CLI-->>CC: printed on stdout
```

- The block is at most 2,200 characters once the handoff excerpt is added, and
  the excerpt at most 1,200. The goal part is never cut; the excerpt shrinks or
  is left out (`MAX_SESSION_START_CHARS`, `MAX_HANDOFF_EXCERPT_CHARS`).
- When `HANDOFF.md` was written at a different event count than the log now
  has, its first heading says "(may be out of date)".
- The block always ends with the action: running `goals next --agent claude`,
  or asking you the open question when a checkpoint is waiting on you.
- It writes nothing. It does run git, to list the repo's worktrees, when the
  session's own folder has no goal in progress.

## 2. UserPromptSubmit: record your reply

Runs every time you send a message. Its only job is to save your own words in
any goal that is waiting on your answer, so a checkpoint can later cite the
exact reply. It prints nothing (anything printed would be added to the
conversation) and never blocks the prompt.

```mermaid
sequenceDiagram
    participant You
    participant CC as Claude Code
    participant CLI as goals hooks user-prompt
    participant AH as agent_hooks.record_user_prompt
    participant GJ as goal.json
    participant ES as EventStore
    participant HF as HANDOFF.md
    You->>CC: type a message
    CC->>CLI: JSON on stdin with prompt, cwd, session_id
    CLI->>AH: only if hook_event_name is UserPromptSubmit
    alt GOALS_RUNNER_STEP is set
        AH-->>CLI: record nothing
    else the text is empty, a slash command, or a host notice
        AH-->>CLI: record nothing
    else
        AH->>GJ: quick check, is any checkpoint waiting on the user
        AH->>ES: replay each goal that might be waiting
        AH->>AH: pick which goal gets this reply
        AH->>ES: append user_message_recorded, actor user-prompt-hook
        AH->>HF: rebuild, without moving the commit record
    end
```

Which goals get the reply (`record_user_prompt`):

1. Only goals that are active or blocked and have a checkpoint put to you.
2. If a checkpoint was asked from this same Claude Code session, the reply goes
   to the goals that asked it, wherever they are.
3. Otherwise the nearest place decides: every waiting goal in this session's own
   checkout; or, from a base checkout whose goals live in worktrees, a waiting
   worktree goal only when it is the only one. With two it is unclear which
   question you are answering, so the reply is recorded nowhere.

Messages longer than 2,000 characters are clipped. A host notice is text the
tool sends on its own, such as a background task reporting back
(`is_automatic_notice` in `src/goals/checkpoints.py`).

**`GOALS_RUNNER_STEP`.** A program that drives agent sessions for you would set
this (any non-empty value) for those sessions. While it is set, the hook records
nothing, because what such a runner types is never your answer and must not
close your question. The unattended run sets it on every step but the one that
delivers your reply to the session that asked (`goals run --reply`). The test bench
removes it from each run's environment (`DROP_ENV` in `bench/run.py`), because
the bench's scripted "yes" must be recorded like a real reply. See
[runner and bench](runner-and-bench.md).

### A recorded reply is checked when it closes a question

The hook takes any caller: a shell can pipe it the same JSON. So when a question
closes on a recorded reply, Goals looks for that reply in the transcript Claude
Code writes for the session (`look_for_reply` in `src/goals/reply_transcript.py`):

| The transcript | What Goals does |
|---|---|
| holds the reply, dated since the question, more often than it already closed other questions | closes the question |
| does not, though the session is being saved (the file shows a tool call still running, or a line dated after the reply) and its newest lines are in a form Goals reads | looks again for 2 seconds, then refuses, and puts the question to you again, so the refused reply stops counting |
| cannot tell: it is missing, unreadable or in a new form, the session is not being saved, or it holds the reply under an origin Goals does not know | closes the question. If a Claude Code session is on the goal's record, every view that shows the reply adds "(Goals could not find it in Claude Code's record)", and the two approvals that lift a rule (`change-kind`, `not-rechecked`) do not close at all: they stay open |

One prompt closes one question. A prompt you send while the agent works has more than
one line in the file, and counts once. A prompt the agent scheduled for itself does not
count, nor does a message from another agent.

It finds the file by the session id, under `CLAUDE_CONFIG_DIR` and `~/.claude`, and
not by the path in the hook's JSON, which a forger writes too. The format is Claude
Code's own and undocumented (measured on 2.1.358).

This is a guard against a one-line forgery, not a lock. These still get past it:

- An agent that starts `claude -p --resume` with its own session, types through a
  pseudo-terminal, appends to the transcript, or points Goals at a folder with a transcript
  it wrote itself (`CLAUDE_CONFIG_DIR`) gets a reply on record that Goals accepts.
- An agent that points Goals at an empty config folder (`HOME=/x CLAUDE_CONFIG_DIR=/x goals ...`),
  or that pipes and closes from a background command while no line is added, makes the
  transcript say nothing. An ordinary question then closes with the mark. A close with the
  mark uses up no prompt, so a real "yes" given then can still back one more reply, also
  one that lifts a rule, and that close has no mark.
- A "yes" you queue and take back before the agent gets it still counts.

On a goal that a Claude Code session worked on, the two approvals that lift a rule
(`change-kind`, `not-rechecked`) can be given only in Claude Code. An answer in Codex, or one
under an origin Goals does not know, leaves them open: ask the question again in a Claude
Code session. Ordinary questions close there, with the mark.

It can also refuse a real reply that you give in a session you resumed without saving it
(`--no-session-persistence`): when the saved part ends in a tool call a crash cut off, or
when the session is resumed with saving before the question is closed. Answer in a saved
session, or close an ordinary question yourself in a terminal with `--unverified`; the two
approvals do not take that flag. When an agent pipes a reply after your real one, only the
newest is looked up, so you have to answer again.

## 3. Stop: keep the agent working, within limits

Runs when the agent is about to end its turn. It does two things. **Blocking is
off unless `GOALS_ENFORCE` is set** to a non-empty value; when on, it blocks the
stop only while the current phase still has work for the agent, and two circuit
breakers hand control back to you so the loop cannot run forever. **The budget
warning** needs no setting: a goal with a budget gets one "still worth it?"
message per session at a quarter and at half of its tokens.

```mermaid
sequenceDiagram
    participant CC as Claude Code
    participant CLI as goals hooks stop
    participant AH as agent_hooks.stop_payload
    participant Log as the goal's event log
    participant TR as session transcript
    CC->>CLI: JSON on stdin with transcript_path, session_id
    CLI->>AH: stop_payload(cwd, transcript_path, session_id)
    AH->>Log: _goal_to_guard replays the goal
    AH->>TR: transcript_token_usage, if there is a budget or GOALS_MAX_TOKENS
    Note over AH: systemMessage if a mark of the budget was just passed
    alt GOALS_ENFORCE is not set
        AH-->>CC: the warning, or empty, and the stop is allowed
    else enforced
        Note over AH: allow if there is no goal to guard
        Note over AH: allow if the goal is complete, failed, paused or blocked
        Note over AH: allow unless build_goal_brief says waiting on the agent
        Note over AH: allow if the token total reached the ceiling
        Note over AH: allow if _circuit_breaker_tripped for the current phase
        AH-->>CC: decision block, with a reason naming the phase
    end
```

The checks run in exactly that order. Details:

- **Which goal is guarded** (`_goal_to_guard`): the session folder's own goal
  while it is active or blocked; otherwise the one goal in progress in another
  worktree. With several, none is guarded. A goal elsewhere whose recorded
  questions and replies all come from other sessions is someone else's, and is
  not guarded either.
- **Waiting on you** means the brief has something for you to answer. Then the
  agent must be free to stop and ask.
- **Token ceiling** (`GOALS_MAX_TOKENS`, else none; the goal's budget is never a
  ceiling, because the agent records it):
  `transcript_token_usage` in `src/goals/token_budget.py` adds up input, output
  and cache tokens of every reply in the transcript file, counting a reply that
  is written on several lines once. A missing or
  unreadable transcript, or a `GOALS_MAX_TOKENS` that is not a positive whole
  number, means no ceiling.
- **Budget warning** (`_budget_warning`): at 25% and 50% of the goal's budget,
  once each per session; which were said, and where the count started, are kept
  in `budget-warned.json` beside the goal's log. The count is this session's
  transcript from the first stop that saw the budget (tokens spent before, on
  other work or before the goal existed, do not count), not the sum of all
  sessions, and hours are not measured. A new budget counts again from where it
  is first seen.
- **Review breaker** (`GOALS_MAX_PHASE_ATTEMPTS`, default 3): trips when the
  latest review is `BLOCKED`, or the latest is `FAIL` and the attempt count has
  reached the cap. See [goal lifecycle](goal-lifecycle.md#the-failed-review-cap).
- **Block** prints `{"decision": "block", "reason": ...}`. The reason tells the
  agent to run `goals check`, record evidence and accept the phase.

## Box to file and function

| Box | File | Function |
|---|---|---|
| Hook wiring | `hooks/hooks.json` | three entries |
| First-run install, never block | `scripts/plugin-bootstrap.sh` | `ensure_goals` |
| Hook commands | `src/goals/cli.py` | `hooks_session_start`, `hooks_user_prompt`, `hooks_stop`, `_hook_stdin_payload` |
| SessionStart | `src/goals/agent_hooks.py` | `session_start_payload`, `_session_start_text`, `_live_goals_elsewhere`, `_with_handoff` |
| Context block | `src/goals/portability.py` | `render_context_block` |
| Handoff excerpt | `src/goals/handoff.py` | `handoff_excerpt` |
| Reply recording | `src/goals/agent_hooks.py` | `record_user_prompt`, `_candidate_goal_dirs`, `_might_be_waiting` |
| Stop gate and budget warning | `src/goals/agent_hooks.py` | `stop_payload`, `_goal_to_guard`, `_block_reason`, `_max_tokens`, `_budget_warning`, `_circuit_breaker_tripped` |
| Token count | `src/goals/token_budget.py` | `transcript_token_usage` |
| Reply check | `src/goals/reply_transcript.py` | `look_for_reply` |
| Codex reply hook | `src/goals/setup.py` | `_install_codex_user_prompt_hook` |

## Environment settings

| Setting | Read by | Effect |
|---|---|---|
| `GOALS_ENFORCE` | `stop_payload` | Turns the Stop gate on |
| `GOALS_MAX_TOKENS` | `_max_tokens` | The only token ceiling of the Stop gate |
| `GOALS_MAX_PHASE_ATTEMPTS` | `resolve_max_phase_attempts` | Failed-review cap, shared by the gate and the Stop hook |
| `GOALS_RUNNER_STEP` | `record_user_prompt` | While set, no reply is recorded |
| `GOALS_UNATTENDED` | `unattended_run` | Stricter proof rules; see [goal lifecycle](goal-lifecycle.md) |
| `CLAUDE_CODE_SESSION_ID` | `current_host_session` | Ties a question to the session that asked it |
