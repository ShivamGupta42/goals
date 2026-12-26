"""Backends for Claude Code plugin hooks.

These produce the JSON payloads Claude Code expects, but live in the package so
they are testable in-process. The plugin's ``hooks.json`` just runs the matching
``goals hooks ...`` command, so there is no fragile standalone script and no
second code path.

- **SessionStart** → inject the context of the goal really in progress: the session's own
  folder's goal, or, when that one is finished or missing, the goal in progress in another of
  the repo's working folders (several are listed). Silent no-op if none.
- **Stop** → block stopping while the current phase still needs the agent, so the
  loop doesn't end mid-phase (off unless ``GOALS_ENFORCE`` is set), and ask "still
  worth it?" at a quarter and half of a goal's token budget (always on). Acts for
  the goal the session-start block names, including one in another working folder;
  when that is ambiguous, it allows the stop and says nothing.
- **UserPromptSubmit** → record the user's own typed words in every goal that is
  waiting on them, so a user checkpoint can cite the actual reply instead of the
  agent's claim that they agreed. Silent; never blocks the prompt.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from goals.brief import build_goal_brief
from goals.checkpoints import MAX_USER_MESSAGE_CHARS  # noqa: F401 - re-exported, see below
from goals.checkpoints import (
    checkpoint_is_asked,
    checkpoint_waits_on_user,
    is_automatic_notice,
    is_future_phase,
    reply_as_recorded,
)
from goals.git_ops import (
    GIT_ALONE,
    NO_CARRY_OVER,
    find_git_root,
    git_in,
    goal_worktrees,
    goals_in,
)
from goals.models import (
    Event,
    EventType,
    GateVerdict,
    GoalSnapshot,
    GoalStatus,
    Phase,
    UserMessage,
)
from goals.portability import render_context_block
from goals.runtime import (
    MAX_PHASE_ATTEMPTS_ENV,
    load_active_snapshot,
    refresh_handoff_quietly,
    resolve_max_phase_attempts,
)
from goals.storage import EventStore, atomic_write_text
from goals.token_budget import transcript_token_usage

#: Re-exported so callers/tests can reach the cap env var via agent_hooks.
MAX_ATTEMPTS_ENV = MAX_PHASE_ATTEMPTS_ENV

# The longest user message kept verbatim is `checkpoints.MAX_USER_MESSAGE_CHARS`, imported
# above so callers and tests still find it here; `checkpoints.reply_as_recorded` clips the rest.

#: Env var that turns the Stop gate on. Off by default so it never nags.
ENFORCE_ENV = "GOALS_ENFORCE"

#: Env var a runner (``goals run --unattended``) sets for the agent sessions it
#: drives. What the runner sends them is never the person's reply, so while it is
#: set the reply hook records nothing. Like ``GOALS_ENFORCE``, any non-empty value
#: counts.
RUNNER_STEP_ENV = "GOALS_RUNNER_STEP"

#: Token ceiling for the enforced Stop gate: the gate stops trapping the agent once the
#: session transcript's billed tokens reach this many — a deterministic budget guard in
#: tokens, not USD. Only the owner sets it. The goal's own budget (`goals assess budget`)
#: never ends the block, because the agent records it; unset means no ceiling, since any
#: fixed number would arbitrarily cut off legitimately long sessions.
MAX_TOKENS_ENV = "GOALS_MAX_TOKENS"

#: Shares of the goal's token budget at which the Stop hook asks "still worth it?".
BUDGET_MARKS = (0.25, 0.5)
#: Beside the goal's log: which marks each session was already told. Not an event: a
#: warning is not progress, and `goals run` reads a step with no new event as silent.
BUDGET_WARNED_FILE = "budget-warned.json"

# Circuit breaker: how many phase-review attempts the Stop gate tolerates before
# it stops trapping the agent and hands control back to the user. Without a cap,
# an enforced Stop hook would re-block a failing review→fix→review loop forever —
# the runaway "huge AI bill" failure mode. The cap (GOALS_MAX_PHASE_ATTEMPTS) is
# resolved by goals.runtime.resolve_max_phase_attempts so the gate and this hook
# share one value and agree; MAX_ATTEMPTS_ENV is re-exported above for callers.


# A goal in one of these states is not the agent's to push on: finished, failed,
# user-paused, or blocked (which means waiting on the user). The Stop gate exempts
# them so it never traps the agent on a goal it shouldn't be advancing.
_NON_BLOCKING_STATUSES = (
    GoalStatus.COMPLETE,
    GoalStatus.FAILED,
    GoalStatus.PAUSED,
    GoalStatus.BLOCKED,
)


#: Most goals listed when several are in progress; the rest are only counted.
MAX_LISTED_GOALS = 5

#: Longest question or objective kept on one line of the session-start block.
_LINE_CHARS = 160

_NEXT_COMMAND = "goals next --agent claude"

#: Most characters of HANDOFF.md the session-start block carries.
MAX_HANDOFF_EXCERPT_CHARS = 1200
#: Most characters of the whole session-start block once the handoff is added (the
#: handoff shrinks or is left out to fit; the goal block itself is never cut).
MAX_SESSION_START_CHARS = 2200


def session_start_payload(cwd: Path) -> str:
    """JSON that injects the goal this session should work from, or "" when there is none.

    The goal in the session's own folder comes first, as it always has. When that goal is
    finished or missing, the repo's other working folders are searched for a goal that is really
    in progress: one is named (with its folder), several are listed so the user can say which.

    A hook must never crash the session, so any failure degrades to a silent no-op (fail-open)
    rather than propagating, and any failure in the new search degrades to exactly what this
    hook gave before it looked past the session's own folder.
    """
    own: GoalSnapshot | None = None
    try:
        own = load_active_snapshot(cwd)
    except Exception:  # noqa: BLE001 - no goal here, or an unreadable one: look elsewhere
        own = None
    try:
        today = render_context_block(own) if own is not None else ""
    except Exception:  # noqa: BLE001 - never crash a session hook; no-op instead
        today = ""
    try:
        text = _session_start_text(cwd, own) or today
    except Exception:  # noqa: BLE001 - the search is an extra: fall back to today's block
        text = today
    if not text:
        return ""
    return json.dumps(
        {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    )


def _session_start_text(cwd: Path, own: GoalSnapshot | None) -> str:
    """The block to inject, or "" to keep today's (own folder's goal, or nothing)."""
    if own is not None and own.status in _RECORDING_STATUSES:
        # Already in the right folder: the same block as ever, plus where things stand.
        head = [render_context_block(own)]
        tail = _status_lines(own)
        return _with_handoff(head, tail, Path(own.topology.worktree_path), own)
    live = _live_goals_elsewhere(cwd)
    if not live:
        return ""
    if len(live) > 1:
        return _several_goals_text(live)
    folder, snapshot = live[0]
    head = [
        render_context_block(snapshot),
        "",
        f"Goal folder: {folder} — work in this folder and read "
        f"{folder}/.goals/GOAL.md (not the session folder's). Run `goals` commands as one "
        f"call: `{goals_in(folder, 'goals <args>')}` ({NO_CARRY_OVER}). Run git as "
        f"`{git_in(folder)} <args>` {GIT_ALONE}. This session's own goal is "
        "finished, missing or unreadable.",
    ]
    tail = _status_lines(snapshot, folder=folder)
    return _with_handoff(head, tail, folder, snapshot, gap=False)


def _with_handoff(
    head: list[str], tail: list[str], folder: Path, snapshot: GoalSnapshot, *, gap: bool = True
) -> str:
    """The block with the top of the goal's HANDOFF.md between the goal and the status lines.

    The status lines stay last ("Next:" is the action, read last). The excerpt gets at most
    MAX_HANDOFF_EXCERPT_CHARS and only what fits under MAX_SESSION_START_CHARS for the
    whole block; today's block is never cut to make room. Reads one file: no git, no writes.
    """
    base = "\n".join([*head, *([""] if gap else []), *tail])
    try:
        from goals.handoff import handoff_excerpt

        goal_dir = folder / ".agent-workflow" / "goals" / snapshot.goal_id
        room = MAX_SESSION_START_CHARS - len(base) - 3  # the blank lines around the excerpt
        excerpt = handoff_excerpt(
            goal_dir, min(MAX_HANDOFF_EXCERPT_CHARS, room), event_count=snapshot.event_count
        )
    except Exception:  # noqa: BLE001 - the handoff is an extra: keep the block without it
        excerpt = ""
    if not excerpt:
        return base
    return "\n".join([*head, "", excerpt, "", *tail])


def _live_goals_elsewhere(cwd: Path) -> list[tuple[Path, GoalSnapshot]]:
    """Goals in progress in the repo's other working folders, newest first.

    The session's own folder is left out: `goals` commands there act on the folder's most
    recently updated goal, so they could not be pointed at a second goal in the same folder.
    """
    found: list[tuple[Path, GoalSnapshot]] = []
    for tier, is_own_checkout in _candidate_goal_dirs(cwd):
        if is_own_checkout:
            continue
        for goal_dir in tier:
            try:
                snapshot = EventStore(goal_dir).snapshot()
            except Exception:  # noqa: BLE001 - an unreadable log: skip that folder, keep going
                continue
            if snapshot.status in _RECORDING_STATUSES:
                found.append((goal_dir.parents[2], snapshot))
    found.sort(key=lambda item: item[1].last_updated, reverse=True)
    return found


def _status_lines(snapshot: GoalSnapshot, *, folder: Path | None = None) -> list[str]:
    """"Waiting on" and "Next" lines: the last thing in the block, so the action is the last read."""
    where = f" (in {folder})" if folder is not None else ""
    run = f"`{_NEXT_COMMAND}`"
    if folder is not None:  # the one call that works from another folder
        run = f"`{goals_in(folder, _NEXT_COMMAND)}` ({NO_CARRY_OVER})"
    question = _open_question(snapshot)
    if question is not None:
        return [f"Waiting on: you — {question}", f"Next: ask the user: {question}{where}"]
    return [
        "Waiting on: the agent (nothing needed from the user)",
        f"Next: run {run}",
    ]


def _open_question(snapshot: GoalSnapshot) -> str | None:
    """What the user has been asked and has not answered yet, or None.

    Reads the saved snapshot only: no git and no writes, because this runs at every session
    start and after every /compact, and must not touch the repo's other working folders. It sees
    asked checkpoints and blocking decisions, not merge-readiness findings (`goals brief` has those).
    """
    for phase in snapshot.phases:
        if is_future_phase(snapshot, phase.phase_id):
            continue  # a later step can't have been asked yet
        for checkpoint in phase.checkpoints:
            if checkpoint_waits_on_user(checkpoint):
                text = checkpoint.title or checkpoint.checkpoint_id
                return _one_line(text.removeprefix("Ask the user:").strip())
    if snapshot.status == GoalStatus.BLOCKED:
        return "a blocking decision is open (run `goals brief` for the question)"
    return None


def _several_goals_text(live: list[tuple[Path, GoalSnapshot]]) -> str:
    lines = [
        "## Goals in progress in this repo",
        "",
        "This session's own goal is finished, missing or unreadable, but these goals are in "
        "progress:",
    ]
    for folder, snapshot in live[:MAX_LISTED_GOALS]:
        waiting = "you" if _open_question(snapshot) is not None else "the agent"
        lines.append(
            f"- {_one_line(snapshot.objective)} (step {snapshot.current_phase or 'none'}, "
            f"waiting on {waiting}): {folder}"
        )
    hidden = len(live) - MAX_LISTED_GOALS
    if hidden > 0:
        lines.append(f"- ...and {hidden} more not shown")
    lines += [
        "",
        "Next: if this conversation has not already settled which goal we are working on, ask "
        "the user which one; then work in that goal's folder and run "
        f"`cd <folder> && {_NEXT_COMMAND}` ({NO_CARRY_OVER}).",
    ]
    return "\n".join(lines)


def _one_line(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= _LINE_CHARS else flat[: _LINE_CHARS - 1].rstrip() + "…"


def stop_payload(
    cwd: Path,
    *,
    enforce: bool | None = None,
    transcript_path: str | None = None,
    session_id: str = "",
) -> str:
    """JSON for the host's Stop hook: block the stop, warn about the budget, both, or "".

    Blocking is opt-in: the stop is blocked only when ``enforce`` is true (defaults to the
    ``GOALS_ENFORCE`` env var) and the current phase needs the agent. The goal guarded is
    the one the session-start block names (see ``_goal_to_guard``); when that is ambiguous
    or nothing matches, the stop is allowed. Never blocks a finished/failed/paused/blocked
    goal, nor one waiting on the user. Two circuit breakers also force a stop even when
    agent work remains: the review-attempt cap, and — when ``transcript_path`` is supplied
    and the owner set ``GOALS_MAX_TOKENS`` — that ceiling. The goal's own budget never
    releases the block: it only drives one "still worth it?" message at each of
    ``BUDGET_MARKS``, enforced or not. All of this reads durable signals only, never the
    transcript's prose. Fail-open: any unexpected error allows the stop rather than
    trapping the agent (a Stop hook that errors out would otherwise be treated as a block).
    """
    if enforce is None:
        enforce = bool(os.environ.get(ENFORCE_ENV))
    if not enforce and not transcript_path:
        return ""  # nothing to block, and nothing to count
    try:
        snapshot, folder = _goal_to_guard(cwd, session_id)
        if snapshot is None:
            return ""
        budget = snapshot.budget
        used = None
        if budget is not None or (enforce and _max_tokens() is not None):
            used = _tokens_used(transcript_path)
        warning = _budget_warning(snapshot, transcript_path, used)
        reason = _block_reason(snapshot, folder, used) if enforce else ""
        payload: dict[str, str] = {}
        if reason:
            payload = {"decision": "block", "reason": f"{reason} {warning}".strip()}
        if warning:
            payload["systemMessage"] = warning
        return json.dumps(payload) if payload else ""
    except Exception:  # noqa: BLE001 - fail open: allow stop rather than trap the agent
        return ""


def _block_reason(snapshot: GoalSnapshot, folder: Path | None, used: int | None) -> str:
    """Why the agent should not stop yet, or "" to allow the stop."""
    if snapshot.status in _NON_BLOCKING_STATUSES:
        return ""
    brief = build_goal_brief(snapshot)
    if brief.waiting_on != "agent":
        return ""  # waiting on the user (or no one) — don't block
    cap = _max_tokens()
    if cap is not None and used is not None and used >= cap:
        # The session has burned through its token budget. Re-blocking would
        # keep spending; hand control back to the user instead.
        return ""
    phase = next((p for p in snapshot.phases if p.phase_id == snapshot.current_phase), None)
    if phase is not None and _circuit_breaker_tripped(phase):
        # The phase has burned through its review-fix attempts (or the gate
        # already returned BLOCKED). Re-blocking would just loop the same
        # failing attempt and spend without converging — hand it back to the
        # user instead. The reason for the stop is recorded on the phase's
        # gate results and surfaces via `goals check`/`goals issues`.
        return ""
    where = f"{phase.phase_id} ({phase.title})" if phase else "the current phase"
    reason = (
        f"Goal '{snapshot.objective}' still has agent work on {where}. "
        "Run `goals check`, record evidence, and accept the phase before "
        "stopping."
    )
    if folder is not None:
        reason += f" Goal folder: {folder} — run `goals` commands from it."
    return reason


def _budget_warning(
    snapshot: GoalSnapshot, transcript_path: str | None, used: int | None
) -> str:
    """"Still worth it?", once per session at each mark of the budget, else "".

    The session's tokens count from the first stop that sees this budget: what the
    session spent before (on other work, or before the goal existed) is not the goal's.
    Never raises: a warning that cannot be worked out must not cost the block decision.
    """
    budget = snapshot.budget
    if budget is None or used is None or not transcript_path:
        return ""
    try:
        worktree = Path(snapshot.topology.worktree_path)
        said_file = worktree / ".agent-workflow" / "goals" / snapshot.goal_id / BUDGET_WARNED_FILE
        try:
            said = dict(json.loads(said_file.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            said = {}
        # A new budget counts again, from where it is first seen.
        key = f"{budget.recorded_at} {Path(transcript_path).stem}"
        entry = said.get(key)
        if isinstance(entry, dict):
            start, warned = int(entry.get("start", 0)), float(entry.get("mark", 0))
        elif isinstance(entry, (int, float)):  # written before the start was kept
            start, warned = 0, float(entry)
        else:
            start, warned = used, 0.0
        spent = max(0, used - start)
        reached = [mark for mark in BUDGET_MARKS if spent >= mark * budget.tokens]
        mark = reached[-1] if reached else 0.0
        if entry is not None and mark <= warned:
            return ""
        said[key] = {"start": start, "mark": max(mark, warned)}
        atomic_write_text(said_file, json.dumps(said))
    except Exception:  # noqa: BLE001 - better no warning than one at every stop
        return ""
    if mark <= warned:
        return ""
    return (
        f"Goals budget: this session has used {spent:,} of {budget.tokens:,} tokens since it "
        f"first saw this budget, past {mark:.0%}. Still worth it? The goal ends when: "
        f"{budget.finish}"
    )


def _goal_to_guard(cwd: Path, session_id: str) -> tuple[GoalSnapshot | None, Path | None]:
    """The goal the Stop gate may block for, and its folder when it is not the session's own.

    The same pick as the session-start block: the session's own folder's goal while it is in
    progress; otherwise the one goal in progress in the repo's other working folders. Several
    such goals are ambiguous and none is guarded, because blocking a session over another
    session's goal is worse than not blocking. A goal elsewhere that carries host-session
    stamps (asked checkpoints, recorded user replies) from other sessions and none from this
    one is someone else's, so it is not guarded either. (None, None) means allow the stop.
    """
    try:
        own = load_active_snapshot(cwd)
    except Exception:  # noqa: BLE001 - no goal here, or an unreadable one: look elsewhere
        own = None
    if own is not None and own.status in _RECORDING_STATUSES:
        return own, None
    live = _live_goals_elsewhere(cwd)
    if len(live) != 1:
        return None, None
    folder, snapshot = live[0]
    if _stamped_by_other_sessions_only(snapshot, session_id):
        return None, None
    return snapshot, folder


def _stamped_by_other_sessions_only(snapshot: GoalSnapshot, session_id: str) -> bool:
    """True when the goal records host sessions and this session is not among them."""
    stamps = {
        checkpoint.asked_session
        for phase in snapshot.phases
        for checkpoint in phase.checkpoints
        if checkpoint.asked_session
    }
    stamps.update(message.session_id for message in snapshot.user_messages if message.session_id)
    return bool(stamps) and session_id not in stamps


def _circuit_breaker_tripped(phase: Phase, *, max_attempts: int | None = None) -> bool:
    """True when the Stop gate should stop trapping the agent on ``phase``.

    Deterministic — reads only durable gate history, never the transcript. The
    decision keys off the *latest* phase-review, so a stale ``BLOCKED``/``FAIL``
    from an earlier cycle can't trip the breaker after a later ``PASS``, and a
    stale ``PASS`` can't mask a newer failure. It trips when either signal fires:

    1. The latest phase-review verdict is ``BLOCKED`` — the gate's own circuit
       breaker (``goals.gates._blocked_after_cap``) already gave up on this phase.
    2. The phase has failed review at least ``max_attempts`` times, as a fallback
       for the case where reviews accumulated as ``FAIL`` without ever flipping to
       ``BLOCKED``. The gate's recorded ``attempts`` count is trusted when higher,
       so the two breakers share a cap and agree.

    A latest verdict of ``PASS`` never trips: the phase is converging, not stuck.
    """
    if max_attempts is None:
        max_attempts = resolve_max_phase_attempts()
    reviews = [r for r in phase.reviews if r.gate_id == "phase-review"]
    if not reviews:
        return False
    latest = reviews[-1]
    if latest.verdict == GateVerdict.PASS:
        return False
    if latest.verdict == GateVerdict.BLOCKED:
        return True
    if latest.verdict != GateVerdict.FAIL:
        return False
    fail_count = sum(1 for r in reviews if r.verdict == GateVerdict.FAIL)
    return max(latest.attempts, fail_count) >= max_attempts


def _tokens_used(transcript_path: str | None) -> int | None:
    """The session transcript's billed tokens, or None when there is no reading of them.

    Deterministic — sums per-call ``usage`` from the transcript file. A missing signal
    can never force a stop.
    """
    if not transcript_path:
        return None
    try:
        return transcript_token_usage(transcript_path).total
    except Exception:  # noqa: BLE001 - never let token accounting break the hook
        return None


def _max_tokens() -> int | None:
    """The owner's token ceiling, ``GOALS_MAX_TOKENS``, else None.

    A set but non-integer or non-positive value disables the ceiling rather than
    guessing a number: silently capping at a wrong value is worse than not capping.
    """
    raw = os.environ.get(MAX_TOKENS_ENV)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def record_user_prompt(cwd: Path, prompt: str, *, session_id: str = "") -> int:
    """UserPromptSubmit backend: record the user's words in the goal waiting on them.

    Scoped so a reply meant for one goal can't close another's checkpoint:

    - A checkpoint asked from a known host session only takes replies typed in
      that same session, so chat in another session never lands in it.
    - For checkpoints with no known session: if the session's checkout holds an
      active goal waiting on the user (in place, or the session runs inside its
      worktree), only that; from a base checkout whose goals live in worktrees,
      only when exactly one goal is waiting — with two, it's ambiguous, so none.

    Only active goals with a checkpoint put to the user record anything, and
    slash commands (``/goals:next``) are commands, not answers. Neither are the
    host's own notices (a background task reporting back), which arrive through
    the same hook. Nothing is recorded while ``GOALS_RUNNER_STEP`` is set: the
    runner's prompts aren't the user's words. Returns how many goals recorded it.
    """
    if os.environ.get(RUNNER_STEP_ENV):
        return 0
    text = prompt.strip()
    if not text or text.startswith("/") or is_automatic_notice(text):
        return 0
    text = reply_as_recorded(text)
    matched: list[tuple[EventStore, str]] = []
    unstamped_tiers: list[tuple[list[tuple[EventStore, str]], bool]] = []
    for goal_dirs, own in _candidate_goal_dirs(cwd):
        unstamped: list[tuple[EventStore, str]] = []
        for goal_dir in goal_dirs:
            if not _might_be_waiting(goal_dir):
                continue
            store = EventStore(goal_dir)
            try:
                snapshot = store.snapshot()
            except Exception:  # noqa: BLE001 - one unreadable goal must not stop the rest
                continue
            if snapshot.status not in _RECORDING_STATUSES:
                continue
            asked = [
                checkpoint
                for phase in snapshot.phases
                for checkpoint in phase.checkpoints
                if checkpoint_is_asked(checkpoint)
            ]
            if session_id and any(c.asked_session == session_id for c in asked):
                matched.append((store, snapshot.goal_id))
            elif any(not c.asked_session for c in asked):
                unstamped.append((store, snapshot.goal_id))
        unstamped_tiers.append((unstamped, own))
    # A session match is unambiguous wherever it is. Otherwise the nearest tier
    # with anything waiting decides: all of the session's own checkout, or a
    # lone waiting worktree goal.
    targets = matched
    if not targets:
        for unstamped, own in unstamped_tiers:
            if unstamped:
                if own or len(unstamped) == 1:
                    targets = unstamped
                break
    recorded = 0
    for store, goal_id in targets:
        try:
            store.append(
                Event(
                    goal_id=goal_id,
                    event_type=EventType.USER_MESSAGE_RECORDED,
                    actor="user-prompt-hook",
                    payload={
                        "message": UserMessage(text=text, session_id=session_id).model_dump()
                    },
                )
            )
        except Exception:  # noqa: BLE001 - e.g. a lock timeout: skip this goal, keep going
            continue
        # A reply is not a record of the agent's work: it rebuilds HANDOFF.md but does
        # not move the commit `goals next` counts new commits from (and runs no git).
        refresh_handoff_quietly(store.goal_dir, record_head=False)
        recorded += 1
    return recorded


#: Goals that can still be waiting on the user (BLOCKED means waiting on them).
_RECORDING_STATUSES = (GoalStatus.ACTIVE, GoalStatus.BLOCKED)


def _candidate_goal_dirs(cwd: Path) -> list[tuple[list[Path], bool]]:
    """Goal dirs this session could be answering, nearest first.

    First the session's own checkout (flagged ``True``), then the repo's goal
    worktrees — consulted only when the own checkout has nothing waiting.
    """
    root = find_git_root(cwd) or cwd.resolve()
    tiers: list[tuple[list[Path], bool]] = [(_goal_dirs_under(root), True)]
    try:
        worktrees = goal_worktrees(root)
    except Exception:  # noqa: BLE001 - not a git repo, or git unavailable
        worktrees = []
    found: list[Path] = []
    for worktree in worktrees:
        if worktree.resolve() != root.resolve():
            found.extend(_goal_dirs_under(worktree))
    tiers.append((found, False))
    return tiers


def _might_be_waiting(goal_dir: Path) -> bool:
    """Cheap pre-check on the saved snapshot before replaying a goal's whole log.

    Runs on every prompt for every goal in the repo, so finished or idle goals
    are skipped without a replay. Anything unreadable is replayed to be safe.
    """
    try:
        state = json.loads((goal_dir / "goal.json").read_text(encoding="utf-8"))
        if state.get("status") not in {status.value for status in _RECORDING_STATUSES}:
            return False
        for phase in state.get("phases", []):
            for checkpoint in phase.get("checkpoints", []):
                if checkpoint.get("status") in {"passed", "waived"}:
                    continue
                if checkpoint.get("needs_user") or checkpoint.get("status") == "needs_user":
                    return True
    except (OSError, ValueError, AttributeError, TypeError):  # the last two: not the shape above
        return True
    return False


def _goal_dirs_under(root: Path) -> list[Path]:
    goals_dir = root / ".agent-workflow" / "goals"
    if not goals_dir.is_dir():
        return []
    return [child for child in sorted(goals_dir.iterdir()) if (child / "goal.json").exists()]
