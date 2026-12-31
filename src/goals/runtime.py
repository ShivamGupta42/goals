from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Literal

from goals.checkpoints import asks_the_user, phase_checkpoint_blockers
from goals.git_ops import (
    DEFAULT_BRANCHES,
    NO_CARRY_OVER,
    create_worktree,
    current_branch,
    find_git_root,
    git_path,
    git_root,
    goal_worktrees,
    goals_in,
    has_commits,
    require_clean_repo,
    slugify,
)
from goals.gates import (
    _shown,
    APPROVAL_ROUTE,
    CHANGE_KIND_CHECKPOINT,
    IN_RUN_ENV,
    NOT_RECHECKED_CHECKPOINT,
    TERMINAL_CONFIRMATION,
    SkippedCheck,
    auto_check_proves,
    check_names,
    empty_check_note,
    goal_findings,
    goal_notes,
    goal_rules_apply,
    precondition_findings,
    proof_targets,
    rerun_findings,
    review_phase,
    revision_blocks,
    stale_proof,
    state_check_note,
    unattended_confirmation_blocks,
    unattended_run,
)
from goals.models import (
    Evidence,
    EvidenceArtifact,
    Event,
    EventType,
    GateResult,
    GateVerdict,
    GoalSnapshot,
    Phase,
    PhaseStatus,
    PreconditionResult,
    RerunResult,
    WorktreeLease,
    utc_now,
)
from goals.proof_inputs import (
    file_sha256,
    goals_record_refusal,
    input_hashes,
    reads_goal_state,
    resolve_input,
    stale_reason,
    text_sha256,
)
from goals.runner.lock import RUNS_FOLDER, LockError, held_by_a_live_run, hold_lock
from goals.storage import (
    EventStore,
    GoalsError,
    atomic_write_text,
    derive_snapshot as derive_snapshot,
)


#: Review-fix cap shared by the gate (``run_gate``) and the enforced Stop hook
#: (``goals.agent_hooks``), so the two breakers always agree. Override with
#: ``GOALS_MAX_PHASE_ATTEMPTS``; a missing, non-integer, or non-positive value
#: falls back to the default so a typo can never disable the cap.
MAX_PHASE_ATTEMPTS_ENV = "GOALS_MAX_PHASE_ATTEMPTS"
DEFAULT_MAX_PHASE_ATTEMPTS = 3


#: How long one check or precondition command may run.
CHECK_TIMEOUT_SECONDS = 120

#: Why a precondition can't run where there is no bash.
NO_BASH = (
    "Goals runs a goal's preconditions under bash with pipefail set, so that a pipe fails "
    "when any part of it fails, and no `bash` was found on PATH."
)

#: Set in the environment of every command the engine runs (a check, a precondition, a
#: rerun). The Goals commands that run checks refuse while it is set: run inside a check,
#: they would start the same checks again inside themselves.
IN_CHECK_ENV = "GOALS_IN_CHECK"

#: How long one rerun of a goal's recorded checks may take in all. A check it does not
#: reach is "not rechecked", which blocks finishing. The variable may only raise the cap:
#: a lower value would choose which checks are skipped (0 skips them all), so it is ignored.
RERUN_CAP_ENV = "GOALS_RERUN_CAP_SECONDS"
DEFAULT_RERUN_CAP_SECONDS = 600.0


def refuse_inside_a_check(command: str) -> None:
    """Raise when this process is a command the engine started as a check or precondition."""
    if os.environ.get(IN_CHECK_ENV):
        raise GoalsError(
            f"`{command}` can't run inside a check or precondition that Goals runs "
            f"({IN_CHECK_ENV} is set): it would run the checks again inside themselves. "
            "Run it from your own shell, not from a check."
        )


def in_a_run(snapshot: GoalSnapshot) -> bool:
    """Whether this command is a step of a live `goals run` on this goal.

    The mark in the environment proves nothing by itself (any shell can set it), so the
    run's own lock must also be held by a live process on this machine. The mark only
    narrows that: without it, another shell is held to the goal's rules while a run works.
    """
    if not os.environ.get(IN_RUN_ENV):
        return False
    goal_dir = Path(snapshot.topology.worktree_path) / ".agent-workflow" / "goals"
    return held_by_a_live_run(goal_dir / snapshot.goal_id / RUNS_FOLDER)


def resolve_max_phase_attempts() -> int:
    raw = os.environ.get(MAX_PHASE_ATTEMPTS_ENV)
    if raw is None:
        return DEFAULT_MAX_PHASE_ATTEMPTS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_PHASE_ATTEMPTS
    return value if value >= 1 else DEFAULT_MAX_PHASE_ATTEMPTS


def default_phases(objective: str) -> list[Phase]:
    return [
        Phase(
            phase_id="P1",
            title="Confirm outcome and plan",
            goal=f"Turn the objective into a clear definition of done: {objective}",
            acceptance_criteria=[
                "The goal has a plain-language objective.",
                "The definition of done is visible.",
                "The next phase is unblocked.",
            ],
        ),
        Phase(
            phase_id="P2",
            title="Inspect project and choose approach",
            goal="Understand the project shape and choose the lowest-risk implementation path.",
            acceptance_criteria=[
                "Relevant files and commands are identified.",
                "Repo-specific risks or constraints are recorded.",
            ],
        ),
        Phase(
            phase_id="P3",
            title="Execute the core change",
            goal="Make the smallest complete change that satisfies the goal.",
            acceptance_criteria=[
                "Changed files are listed.",
                "Checks or tests are recorded.",
                "Known gaps are explicit.",
            ],
        ),
        Phase(
            phase_id="P4",
            title="Review, explain, and close",
            goal="Verify the outcome, explain decisions, and capture learnings.",
            acceptance_criteria=[
                "Evidence proves the definition of done.",
                "Remaining risks are listed or empty.",
                "Dashboard reflects final state.",
            ],
        ),
    ]


Workspace = Literal["auto", "worktree", "in_place"]
GOALS_METADATA_PREFIXES = (".agent-workflow/", ".goals/")


@dataclass
class WorkspacePlan:
    """Resolved decision for where a goal's work happens."""

    mode: Literal["worktree", "in_place"]
    repo: Path
    is_git: bool
    base_branch: str
    #: True only for `auto` on a feature branch — the caller may prompt to offer
    #: in-place vs worktree. On a default branch the choice is forced (worktree).
    ambiguous: bool


def resolve_workspace(
    base: Path, *, requested: Workspace = "auto", new_project_created: bool = False
) -> WorkspacePlan:
    """Decide worktree vs in-place vs non-git, pure (no side effects).

    Policy:
    - **Non-git directory** → in-place (full non-git support); no isolation.
    - **Default branch (main/master)** → always a worktree; goals never modifies
      the base checkout. Any `--in-place` request is overridden here.
    - **Feature branch** → honor `--worktree`/`--in-place`; `auto` defaults to
      working **in place** (the calm, no-cd path) and flags `ambiguous` so an
      interactive caller can still offer a worktree for parallel goals.
    - **Freshly created `--new` project** → worktree unless `in_place` requested.
    """
    git = find_git_root(base)
    if git is None:
        return WorkspacePlan("in_place", base.resolve(), False, "", False)
    branch = current_branch(git)
    # Protected-branch guard FIRST so nothing (incl. --new --in-place, since a
    # fresh repo starts on a default branch) can work in place on main/master.
    if branch in DEFAULT_BRANCHES:
        return WorkspacePlan("worktree", git, True, branch, False)
    if new_project_created:
        mode = "in_place" if requested == "in_place" else "worktree"
        return WorkspacePlan(mode, git, True, branch, False)
    if requested == "worktree":
        return WorkspacePlan("worktree", git, True, branch, False)
    if requested == "in_place":
        return WorkspacePlan("in_place", git, True, branch, False)
    return WorkspacePlan("in_place", git, True, branch, True)  # auto → in-place, prompt-able


def create_goal(
    objective: str,
    cwd: Path,
    *,
    autonomy: str = "standard",
    why: str = "",
    new_project: Path | None = None,
    workspace: Workspace = "auto",
    phases: list[Phase] | None = None,
    definition_of_done: list[str] | None = None,
    allow_untracked: bool = False,
    budget_required: bool = False,
) -> GoalSnapshot:
    base = _ensure_repo(cwd, new_project) if new_project is not None else cwd
    plan = resolve_workspace(base, requested=workspace, new_project_created=new_project is not None)
    goal_id = slugify(objective)
    if plan.mode == "in_place":
        existing = _existing_goal_ids(plan.repo)
        # In-place is one goal per repo root. Refuse ANY existing goal here —
        # including a same-id slug collision (two different objectives that
        # slugify alike), which would otherwise append a second goal_created
        # event into the first goal's log and silently discard this objective.
        if existing:
            raise GoalsError(
                f"A goal is already active here ({', '.join(existing)}). Finish it, "
                "or run the new goal in its own worktree with `--worktree` "
                "(worktrees are how you run several goals at once)."
            )
    if plan.mode == "worktree":
        # A new worktree is cut from HEAD, so untracked files stay behind. A caller that
        # tells the user which ones (``goals start``) passes allow_untracked=True.
        require_clean_repo(
            plan.repo, ignored_prefixes=GOALS_METADATA_PREFIXES, allow_untracked=allow_untracked
        )
        if not has_commits(plan.repo):
            raise GoalsError(
                "Repository has no commits. Create an initial commit before creating a goal."
            )
        worktree, branch = create_worktree(plan.repo, goal_id, objective)
    else:
        worktree, branch = plan.repo, plan.base_branch
    lease = WorktreeLease(
        base_repo=str(plan.repo),
        base_branch=plan.base_branch,
        worktree_path=str(worktree),
        branch=branch,
    )
    snapshot = GoalSnapshot(
        goal_id=goal_id,
        objective=objective,
        why=why or "Keep a long-running agent task understandable, reviewable, and resumable.",
        definition_of_done=definition_of_done
        if definition_of_done is not None
        else [
            "All phases are accepted.",
            "The dashboard shows no blocking decisions.",
            "Evidence exists for completed work.",
        ],
        autonomy=autonomy,  # type: ignore[arg-type]
        budget_required=budget_required,
        topology=lease,
        phases=[phase.model_copy(deep=True) for phase in phases]
        if phases is not None
        else default_phases(objective),
        current_phase=(phases[0].phase_id if phases else None) if phases is not None else "P1",
        last_updated=utc_now(),
    )
    goal_dir = Path(worktree) / ".agent-workflow" / "goals" / goal_id
    store = EventStore(goal_dir)
    store.append(
        Event(
            goal_id=goal_id,
            event_type=EventType.GOAL_CREATED,
            payload={"snapshot": snapshot.model_dump()},
        )
    )
    created = store.snapshot()
    _refresh_portable_export(created)
    _record_head(goal_dir)
    if plan.is_git:
        write_workflow_gitignore(plan.repo)
        if Path(worktree) != plan.repo:
            write_workflow_gitignore(worktree)
    return created


def active_goal_dir(cwd: Path) -> Path:
    # Fall back to cwd when not in a git repo, so non-git in-place goals resolve.
    repo = find_git_root(cwd) or cwd.resolve()
    goals_dir = repo / ".agent-workflow" / "goals"
    goals = sorted(p for p in goals_dir.iterdir() if p.is_dir()) if goals_dir.exists() else []
    if not goals:
        raise GoalsError("No active goal in this directory." + _goal_location_hint(repo))
    if len(goals) > 1:
        active = [p for p in goals if (p / "goal.json").exists()]
        if not active:
            names = ", ".join(p.name for p in goals)
            raise GoalsError(f"No readable goal among ({names}). Run `goals repair`.")
        if len(active) == 1:
            return active[0]
        # Several goals share this directory (in-place goals). Act on the most
        # recently updated rather than bricking; creating a second in-place goal
        # is refused at start, so this is rare and resilient by design.
        return max(active, key=_goal_updated_at)
    return goals[0]


def _existing_goal_ids(repo: Path) -> list[str]:
    goals_dir = repo / ".agent-workflow" / "goals"
    if not goals_dir.is_dir():
        return []
    return sorted(p.name for p in goals_dir.iterdir() if p.is_dir() and (p / "goal.json").exists())


def _goal_updated_at(goal_dir: Path) -> str:
    """Sort key for picking the active goal: the snapshot's last_updated.

    Falls back to the file mtime if the snapshot can't be read, so resolution
    never crashes on a malformed goal.json.
    """
    state = goal_dir / "goal.json"
    try:
        import json

        data = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("last_updated", "")) if isinstance(data, dict) else ""


def _goal_location_hint(repo: Path) -> str:
    """Tell the user where the goal actually lives.

    The common mistake is running a command from the base checkout after
    `goals start`, where no goal state exists — the state is in the goal's
    worktree. Name those worktrees so the next step is obvious.
    """
    worktrees = goal_worktrees(repo)
    if not worktrees:
        return (
            ' No goal exists for this repo yet. Run `goals start "<objective>"` to '
            "create one, then run each `goals` command as one call from the worktree it "
            f"prints: `cd <worktree> && goals next` ({NO_CARRY_OVER})."
        )
    listing = "\n".join(f"  {goals_in(path, 'goals <command>')}" for path in worktrees)
    return (
        " A goal's state lives in its own worktree, not here. Re-run your command as one "
        f"call from there ({NO_CARRY_OVER}):\n" + listing
    )


def load_active_snapshot(cwd: Path) -> GoalSnapshot:
    return EventStore(active_goal_dir(cwd)).snapshot()


def append_event(
    cwd: Path, event: Event, *, guard: Callable[[list[Event]], None] | None = None
) -> GoalSnapshot:
    goal_dir = active_goal_dir(cwd)
    store = EventStore(goal_dir)
    store.append(event, guard=guard)
    snapshot = store.snapshot()
    _refresh_portable_export(snapshot)
    _refresh_discovery_notes(snapshot, goal_dir)
    refresh_handoff_quietly(goal_dir, snapshot=snapshot)
    return snapshot


def refresh_handoff_quietly(
    goal_dir: Path, *, record_head: bool = True, snapshot: GoalSnapshot | None = None
) -> None:
    """Rebuild HANDOFF.md after an event. The event is already saved, so a failure here
    (a full disk, an unreadable log) must not fail the command that wrote it."""
    from goals.handoff import refresh_handoff

    try:
        refresh_handoff(goal_dir, record_head=record_head, snapshot=snapshot)
    except Exception:  # noqa: BLE001 - HANDOFF.md is a derived view; the log is the record
        pass


def _record_head(goal_dir: Path) -> None:
    from goals.handoff import record_head_quietly

    record_head_quietly(goal_dir)


def _refresh_discovery_notes(snapshot: GoalSnapshot, goal_dir: Path) -> None:
    from goals.discovery_notes import refresh_discovery_notes

    refresh_discovery_notes(snapshot, goal_dir)


def _refresh_portable_export(snapshot: GoalSnapshot) -> None:
    from goals.projections import refresh_portable_export

    refresh_portable_export(snapshot)


def transition_phase(cwd: Path, phase_id: str, action: Literal["start", "accept"]) -> GoalSnapshot:
    """Start or accept a phase. One accept runs at a time, so that "does this one finish the
    goal?" and the rerun it then owes still hold when the accept is written: the goal is
    never on record as complete without that rerun, whatever stops the command."""
    if action != "accept":
        return _transition_phase(cwd, phase_id, action)
    refuse_inside_a_check(f"goals phase accept {phase_id}")
    try:
        with hold_lock(active_goal_dir(cwd) / "accept", started_at=utc_now()):
            return _transition_phase(cwd, phase_id, action)
    except LockError as exc:
        raise GoalsError(
            f"Another accept of this goal is running. Try again when it is done. ({exc})"
        ) from exc


def _transition_phase(
    cwd: Path, phase_id: str, action: Literal["start", "accept"]
) -> GoalSnapshot:
    snapshot = load_active_snapshot(cwd)
    phase = _find_phase(snapshot, phase_id)
    guard = None
    if action == "start":
        event_type = EventType.PHASE_STARTED
    elif action == "accept":
        _refuse_accept(snapshot, phase)
        if all(p.status == PhaseStatus.ACCEPTED for p in snapshot.phases if p is not phase):
            # This accept would finish the goal: its rerun runs the recorded checks and the
            # goal's preconditions again. It can take minutes, so what is on record after it
            # is judged again, and the write is refused if anything is recorded after that.
            last = snapshot.phases[-1].phase_id
            rerun = rerun_checks(cwd, also=phase_id, preconditions_for=last)
            snapshot = load_active_snapshot(cwd)
            phase = _find_phase(snapshot, phase_id)
            _refuse_finishing(cwd, snapshot, phase_id, rerun)
            _refuse_accept(snapshot, phase)
            guard = _nothing_recorded_since(snapshot.event_count, phase_id)
        event_type = EventType.PHASE_ACCEPTED
    else:
        raise GoalsError(f"Unsupported phase transition: {action}")
    payload = {"phase_id": phase_id}
    if action == "accept":
        payload["proof_revision"] = phase.proof_revision
    updated = append_event(
        cwd, Event(goal_id=snapshot.goal_id, event_type=event_type, payload=payload), guard=guard
    )
    if action == "accept" and _find_phase(updated, phase_id).proof_revision != phase.proof_revision:
        raise GoalsError(
            f"{phase_id}'s evidence changed while it was being accepted, so it is not accepted. "
            f"Run `goals phase verify {phase_id}` and `goals phase review {phase_id}` again."
        )
    return updated


def _refuse_accept(snapshot: GoalSnapshot, phase: Phase) -> None:
    """Raise when ``phase`` can't be accepted on what ``snapshot`` holds."""
    phase_id = phase.phase_id
    blocked = revision_blocks(snapshot, phase_id)
    if blocked:
        raise GoalsError(blocked)
    checkpoint_issues = phase_checkpoint_blockers(phase)
    if checkpoint_issues:
        raise GoalsError(
            "Required checkpoint must pass or be waived before acceptance: "
            + "; ".join(checkpoint_issues)
        )
    if not phase.reviews or phase.reviews[-1].verdict != GateVerdict.PASS:
        raise GoalsError(
            f"Latest phase review must pass before accepting {phase_id}. "
            f"Record evidence, then run `goals phase review {phase_id}` and fix "
            "any findings first."
        )
    # Something to prove may have been bound to this phase after that review
    # passed (a desired property or load-bearing assumption): it needs its own
    # executed check before the phase counts as done.
    load_bearing, desired = proof_targets(snapshot, phase_id)
    verifications = phase.evidence.verifications if phase.evidence is not None else []
    unproven = [
        target_id
        for target_id, _ in [*load_bearing, *desired]
        if not any(auto_check_proves(v, target_id, unattended_run()) for v in verifications)
    ]
    if unproven:
        raise GoalsError(
            f"{phase_id}'s last review passed before {', '.join(unproven)} had to be proven "
            "here. Add an automated check covering each, run "
            f"`goals phase verify {phase_id}`, then `goals phase review {phase_id}` again."
            + (empty_check_note(verifications) if unattended_run() else "")
            + state_check_note(verifications)
        )
    # The same holds for what the goal itself needs, and for a check's inputs.
    lacking = goal_findings(
        snapshot,
        phase_id,
        phase.precondition_results,
        in_run=in_a_run(snapshot),
    )
    lacking += stale_proof(phase, Path(snapshot.topology.worktree_path))
    if lacking:
        raise GoalsError(
            f"{phase_id} can't be accepted on its last review. "
            + " ".join(finding.message for finding in lacking)
            + f" Then run `goals phase review {phase_id}` and `goals phase accept {phase_id}` again."
        )
    if unattended_run():
        unconfirmed = unattended_confirmation_blocks(snapshot, phase_id)
        if unconfirmed:
            raise GoalsError(unconfirmed)


def _nothing_recorded_since(seen: int, phase_id: str) -> Callable[[list[Event]], None]:
    """A guard for the finishing accept's write: refuse it when anything but a user's
    message was recorded after the accept last judged the goal (``seen`` events)."""

    def guard(events: list[Event]) -> None:
        if any(e.event_type != EventType.USER_MESSAGE_RECORDED for e in events[seen:]):
            raise GoalsError(
                f"The goal changed while {phase_id} was being accepted, so it is not accepted. "
                f"Run `goals phase accept {phase_id}` again."
            )

    return guard


def claim_worktree(cwd: Path) -> WorktreeLease:
    snapshot = load_active_snapshot(cwd)
    lease = snapshot.topology
    worktree = Path(lease.worktree_path)
    if not worktree.exists():
        raise GoalsError(
            f"Goal workspace missing: {worktree}. It was moved or removed; "
            "recreate the goal or run from the correct path."
        )
    # Non-git in-place goals (no branch) and dirs that are no longer git repos
    # have no branch to verify — the path existing is the only invariant.
    if not lease.branch or find_git_root(worktree) is None:
        return lease
    branch = current_branch(worktree)
    if branch != lease.branch:
        raise GoalsError(
            f"Expected branch {lease.branch}, found {branch}. "
            f"`git switch {lease.branch}` (or cd into the goal's worktree)."
        )
    return lease


def run_gate(cwd: Path, phase_id: str, *, max_attempts: int | None = None) -> GateResult:
    refuse_inside_a_check(f"goals phase review {phase_id}")
    if max_attempts is None:
        max_attempts = resolve_max_phase_attempts()
    snapshot, phase = _reviewable(cwd, phase_id)
    checked: list[PreconditionResult] = []
    if goal_rules_apply(snapshot, phase_id):
        checked = _check_preconditions(cwd, snapshot, phase_id)
    rerun = None
    if phase_id == snapshot.phases[-1].phase_id:
        rerun = rerun_checks(cwd, also=phase_id)
    # A command can run for minutes: judge what is on record now, not before it ran.
    snapshot, phase = _reviewable(cwd, phase_id)
    attempt = _failed_review_count(cwd, phase_id) + 1
    goal = goal_findings(snapshot, phase_id, checked, in_run=in_a_run(snapshot))
    notes = []
    if goal_rules_apply(snapshot, phase_id):
        notes = goal_notes(snapshot) + replaced_precondition_notes(cwd)
    if rerun is not None:
        agreed = accepted_unrechecked(cwd, snapshot)
        goal += rerun_findings(
            snapshot,
            rerun.not_rechecked,
            agreed,
            reviewing=phase_id,
            refused=rerun.refused,
            worktree=Path(snapshot.topology.worktree_path),
        )
        notes += rerun_notes(rerun, agreed)
    load_bearing, desired = proof_targets(snapshot, phase_id)
    result = review_phase(
        phase,
        load_bearing=load_bearing,
        desired=desired,
        attempt=attempt,
        max_attempts=max_attempts,
        unattended=unattended_run(),
        worktree=Path(snapshot.topology.worktree_path),
        goal=goal,
        notes=notes,
    )
    result.proof_revision = phase.proof_revision
    updated = append_event(
        cwd,
        Event(
            goal_id=snapshot.goal_id,
            event_type=EventType.PHASE_REVIEWED,
            payload={"phase_id": phase_id, "gate_result": result.model_dump()},
        ),
    )
    if (
        result.verdict == GateVerdict.PASS
        and _find_phase(updated, phase_id).proof_revision != result.proof_revision
    ):
        raise GoalsError(
            f"{phase_id}'s evidence changed while it was being reviewed, so this pass does not "
            f"count. Run `goals phase review {phase_id}` again."
        )
    return result


def _reviewable(cwd: Path, phase_id: str) -> tuple[GoalSnapshot, Phase]:
    """The goal as it is on record now, refusing a phase that can't be reviewed."""
    snapshot = load_active_snapshot(cwd)
    phase = _find_phase(snapshot, phase_id)
    blocked = revision_blocks(snapshot, phase_id)
    if blocked:
        raise GoalsError(blocked)
    return snapshot, phase


def _failed_review_count(cwd: Path, phase_id: str) -> int:
    """Failed phase reviews of ``phase_id`` since it was last accepted.

    Counted from the event log, not from ``phase.reviews``: recording evidence or
    re-running checks clears the stored reviews so a stale pass can't carry over,
    which would reset the count every fix round and the cap would never trip.

    Only an accept resets the count. Starting a phase or a Discovery revision does
    not reset it on its own, so an agent can't dodge the cap; a phase that is
    reopened after being accepted still starts fresh, because the accept already
    reset it. Reviews that wait on the user (``NEEDS_HUMAN``) are not failures of
    the agent and are not counted. The rule itself is ``failed_review_count``.
    """
    return failed_review_count(EventStore(active_goal_dir(cwd)).read_events(), phase_id)


def failed_review_count(events: Sequence[Event], phase_id: str) -> int:
    """Failed ``phase-review`` reviews of ``phase_id`` in ``events`` since its last accept.

    A verdict of ``PASS`` or ``NEEDS_HUMAN`` is not a failure, a review from any
    other gate is not counted, and a ``phase_accepted`` of the phase sets the count
    back to 0. Pure: reads only the events given.
    """
    count = 0
    for event in events:
        if event.payload.get("phase_id") != phase_id:
            continue
        if event.event_type == EventType.PHASE_ACCEPTED:
            count = 0
        elif event.event_type == EventType.PHASE_REVIEWED:
            gate = event.payload.get("gate_result") or {}
            if gate.get("gate_id") == "phase-review" and gate.get("verdict") not in {
                GateVerdict.PASS,
                GateVerdict.NEEDS_HUMAN,
            }:
                count += 1
    return count


class _CheckRefused(Exception):
    """The check holds a command an unattended session is refused; nothing was run."""


#: What a shell takes before a command, besides ``(``.
_BEFORE_A_COMMAND = {"{", "!", "if", "then", "else", "elif", "do", "while", "until"}
#: Programs that only run the command after them, each with its options that take a value
#: as a word of their own.
_WRAPPERS = {
    "time": {"-f", "-o"},
    "command": set(),
    "exec": {"-a"},
    "nohup": set(),
    "nice": {"-n", "--adjustment"},
    "env": {"-u", "--unset", "-C", "--chdir", "-P"},
}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
#: The same options of ``timeout``, a shell, ``git`` and ``uv run`` (from its help).
_TIMEOUT_VALUES = {"-s", "--signal", "-k", "--kill-after"}
_SHELL_VALUES = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
_GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
_UV_VALUES = set(
    "--extra --no-extra --group --no-group --only-group --no-editable-package --env-file -w "
    "--with --with-editable --with-requirements --package --python-platform --index "
    "--default-index -i --index-url --extra-index-url -f --find-links --index-strategy "
    "--keyring-provider -P --upgrade-package --upgrade-group --resolution --prerelease "
    "--prerelease-package --fork-strategy --exclude-newer --exclude-newer-package "
    "--no-sources-package --reinstall-package --link-mode -C --config-setting "
    "--config-settings-package --no-build-isolation-package --no-build-package "
    "--no-binary-package --cache-dir --refresh-package -p --python --color --tls-ca-store "
    "--allow-insecure-host --directory --project --config-file".split()
)


class _BodyLine(str):
    """A line of a here-document: a command only if a shell reads the body. ``source`` is
    the body as written, quotes and all, for ``_BASH_FORM``."""

    source = ""


#: What bash reads otherwise than sh, found anywhere in a here-document body a shell runs.
#: Quotes are not followed there, so this errs toward refusing.
_BASH_FORM = re.compile(
    r"""\$['"]|[<>]\(|\|&|&>|;;?&|[$<>&|;]\\\n|\{[^\n]*?(?:,|\.\.)"""
    r"""|(?:^|[;&|(]\s*)(?:coproc|\[\[|function|builtin|select)(?=\s)|\w\s*\(\s*\)""",
    re.MULTILINE,
)
#: Command words bash reads otherwise than sh, or that hide the command they run.
_BASH_WORDS = {"coproc", "[[", "function", "builtin", "select"}


def _commands_in(
    text: str, at: int = 0, end: str = "", in_quotes: bool = False
) -> tuple[list[str], int]:
    """The commands in a shell text, as typed, and where the reading stopped.

    Cut at ``;``, ``&``, ``|`` and new lines outside quotes. Comments are left out. The
    body of a ``$(...)`` or a backtick pair is read the same way, and its commands are
    listed too. A ``${...}`` is part of its word: only quotes and substitutions count in
    it, and with ``in_quotes`` (it stands in double quotes) a single quote does not.
    The lines of a here-document are listed as ``_BodyLine`` (see ``_in_here_document``).
    ValueError for a quote, a substitution, a ``${`` or a here-document never closed.
    """
    import re
    import shlex

    commands: list[str] = []
    waiting: list[list] = []  # here-documents whose body comes after this line
    shifts_until = _arithmetic_end(text, at - 1) if end == ")" else 0  # `$((1 << 2))`
    command, quoted, depth = "", False, 0
    word_may_start = True
    while at < len(text):
        char, two, could_start = text[at], text[at : at + 2], word_may_start
        word_may_start = False
        if two == "\\\n":  # the line goes on
            at += 2
            word_may_start = could_start
        elif char == "\\":
            command += two
            at += 2
        elif char == "'" and not quoted and not in_quotes:
            close = text.index("'", at + 1) + 1
            command += text[at:close]
            at = close
        elif two in ("$'", '$"') and not quoted and not in_quotes and end != "<<":
            raise ValueError(f"bash reads {two}...' otherwise than sh")
        elif two == "$(":
            inner, at = _commands_in(text, at + 2, ")")
            commands += inner
            command += "$"  # stands for its output
        elif two == "${":
            start = at + 2
            inner, at = _commands_in(text, start, "}", quoted or in_quotes)
            # After any operator but - = + ? a shell may read a single quote another way.
            default = r"!?(?:\w+|[@*#?$!-])(?:\[[^]]*\])?:?[-=+?]"
            if "'" in text[start:at] and not re.match(default, text[start:at]):
                raise ValueError("a single quote in a ${...}")
            commands += inner[:-1]  # the last one is the text of the ${...} itself
            command += "$"
        elif char == "`":
            body = re.compile(r"`((?:\\.|[^`\\])*)`", re.DOTALL).match(text, at)
            if body is None:
                raise ValueError("a backtick is not closed")
            escaped = r'\\([\\$`"])' if quoted or in_quotes else r"\\([\\$`])"
            commands += _commands_in(re.sub(escaped, r"\1", body[1]))[0]
            command += "$"
            at = body.end()
        elif quoted or (char == '"' and end != "<<"):
            quoted ^= char == '"'
            command += char
            at += 1
        elif end in ("}", "<<") and char != end:
            command += char
            at += 1
        elif at >= shifts_until and (
            two in ("<(", ">(", "|&", "&>") or text.startswith((";&", ";;&"), at)
        ):
            raise ValueError(f"bash reads {two} otherwise than sh")
        elif char == "(" and at >= shifts_until and command.strip() and re.match(
            r"\(\s*\)", text[at:]
        ):
            raise ValueError("a function definition hides the commands it runs")
        elif char == "{" and _brace_expansion_at(text, at):
            raise ValueError("bash reads a word like {a,b} or {1..3} as several words")
        elif char in "&|" and re.search(r"(?<!\\)(?:[<>]&|>\|)$", command[-2:] + char):
            # `2>&1` and `>|log` are redirects: no cut
            command += char
            at += 1
        elif two == "((" and at >= shifts_until and set(command.split()) <= _BEFORE_A_COMMAND:
            shifts_until = _arithmetic_end(text, at)
            depth += 2
            command += two
            at += 2
            word_may_start = True
        elif two == "<<" and at >= shifts_until:
            if text.startswith("<<<", at):  # a here-string: one word, on this line
                command += "<<<"
                at += 3
                continue
            word = r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\s;&|<>()'"\\])+"""
            here = re.compile(rf"<<(-?)[ \t]*({word})", re.DOTALL).match(text, at)
            # Perhaps a shift, in `((` or in `a[1<<x]`.
            if here is None or "((" in command or re.search(r"""[\w$]\[[^]'"]*$""", command):
                raise ValueError("a here-document has no clear delimiter")
            if re.search(r"""\$['"]""", here[2]):
                raise ValueError("shells read this delimiter in different ways")
            literal = bool(re.search(r"""['"\\]""", here[2]))
            waiting.append(["", here[1], "".join(shlex.split(here[2])), literal])
            command += "<<_"
            at = here.end()
        elif char == "#" and could_start and at >= shifts_until:
            at = (text + "\n").index("\n", at)
        elif char in ";&|\n":
            commands.append(command)
            for document in waiting:
                document[0] = document[0] or command  # the command it feeds
            command, word_may_start = "", True
            at += 1
            if char == "\n":
                for document in waiting:
                    inner, at = _in_here_document(text, at, *document)
                    commands += inner
                waiting = []
        elif char == end and not depth and not waiting:
            return [*commands, command], at + 1
        else:
            depth += (char == "(") - (char == ")")
            word_may_start = char in " \t<>()"
            command += char
            at += 1
    if quoted or waiting or end not in ("", "<<"):
        raise ValueError("a quote, a substitution or a here-document is not closed")
    return [*commands, command], at


def _brace_expansion_at(text: str, at: int) -> bool:
    """Whether the ``{`` at ``at``, outside quotes, starts what bash expands into several
    words: a ``,`` or ``..`` outside quotes before its ``}``, in the same word. A
    substitution inside counts too, since it can hold either."""
    depth, quote, i = 0, "", at
    while i < len(text):
        char = text[i]
        if quote:
            if char == quote:
                quote = ""
            elif char == "\\" and quote == '"':
                i += 1
        elif char == "\\":
            i += 1
        elif char in "'\"":
            quote = char
        elif depth and (char == "`" or text.startswith(("$(", "${"), i)):
            return True
        elif char.isspace() or char in ";&|<>()":
            return False
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if not depth:
                return False
        elif char == "," or text.startswith("..", i):
            return True
        i += 1
    return False


def _arithmetic_end(text: str, at: int) -> int:
    """Where the ``((...))`` that starts at ``at`` ends; 0 when it is not arithmetic.

    As a shell tells it from nested subshells: the second ``(`` closes right before the
    first one does.
    """
    import re

    if not text.startswith("((", at):
        return 0
    depth = 0
    parts = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|[()]""", re.DOTALL)
    for part in parts.finditer(text, at):
        depth += (part[0] == "(") - (part[0] == ")")
        if part[0] == ")" and depth == 1:
            return part.end() + 1 if text.startswith(")", part.end()) else 0
    return 0


def _in_here_document(
    text: str, at: int, command: str, dash: str, delimiter: str, literal: bool
) -> tuple[list[str], int]:
    """The commands in the here-document whose body starts at ``at``, and where it ends.

    The body is not read as shell text, so an odd quote in it is fine. But a shell in the
    check may run it (``cat <<EOF | sh``), so its lines are listed as possible commands,
    cut at ``;``, ``&`` and ``|`` whatever the quotes. A shell without ``-c`` reads the
    whole body as commands. Unless the delimiter is quoted, the substitutions in it run too.
    """
    import re

    lines: list[str] = []
    while True:
        if at >= len(text):
            raise ValueError("a here-document is not closed")
        stop = (text + "\n").index("\n", at)
        line, at = text[at:stop], stop + 1
        if dash:
            line = line.lstrip("\t")
        if line == delimiter:
            break
        lines.append(line)
    if not literal and lines and lines[-1].endswith("\\"):
        raise ValueError("the line before the delimiter goes on")
    body = "\n".join(lines)
    joined = body.replace("\\\n", "")  # lines that go on, as a shell joins them
    if not literal and delimiter in joined.split("\n"):
        raise ValueError("a joined line ends the here-document")
    commands: list[str] = []
    for version in {body, joined}:
        plain = re.sub(r"""['"\\]""", "_", version)  # no quotes: `"git` is not `git`
        for piece in re.split(r"[;\n]|(?<![<>])[&|]", plain):
            line = _BodyLine(piece)
            line.source = version
            commands.append(line)
    words = _plain_command(_words(command))
    if words and words[0] in _SHELLS and _inline_script(words) is None:
        script = body if literal else re.sub(r"\\([\\$`])", r"\1", body)
        commands += _commands_in(script)[0]
    elif not literal:
        commands += _commands_in(body, 0, "<<", True)[0][:-1]
    return commands, at


def _words(command: str) -> list[str]:
    import re
    import shlex

    # Drop the 2 of `2>log`, and keep a redirect apart from a parenthesis before it.
    command = re.sub(r"(?<![^\s()])\d*(?=[<>])", " ", command)
    lexer = shlex.shlex(command, posix=True, punctuation_chars="<>()")  # these end a word
    lexer.whitespace_split, lexer.commenters = True, ""
    return list(lexer)


def _inline_script(words: list[str]) -> str | None:
    """The text a shell command gives with ``-c``."""
    import re

    text = _after_options(words[1:], _SHELL_VALUES)
    options = words[1 : len(words) - len(text)]
    if text and any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", o) for o in options):
        return text[0]
    return None


def _after_options(words: list[str], values: set[str]) -> list[str]:
    """The words after the leading options; those in ``values`` take the next word too."""
    at = 0
    while at < len(words) and words[at].startswith(("-", "+")):
        if words[at] == "--":
            return words[at + 1 :]
        at += 2 if words[at] in values else 1
    return words[at:]


def _plain_command(words: list[str]) -> list[str]:
    """The command itself: no redirects, nothing before the program, no path to it."""
    import re

    plain: list[str] = []
    rest = iter(words)
    for word in rest:
        if word and set(word) <= {"<", ">"}:
            if next(rest, "") in ("&", "|"):  # `>& log`, `>| log`
                next(rest, "")
        else:
            plain.append(word)
    while plain:
        first, after = plain[0], plain[1:]
        name = first.rsplit("/", 1)[-1]
        if first in _BEFORE_A_COMMAND or not first.strip("("):
            plain = after
        elif re.match(r"[A-Za-z_]\w*=", first):
            plain = [] if after[:1] == ["("] else after  # `tools=(curl wget)` is a list
        elif name == "command" and after[:1] in (["-v"], ["-V"]):
            return []  # only asks where a program is
        elif name in _WRAPPERS:
            plain = _after_options(after, _WRAPPERS[name])
            options = after[: len(after) - len(plain)]
            if name == "env" and any(re.match(r"-(?:[^-uCP]*S|-s)", o) for o in options):
                raise ValueError("env -S holds a command as text")
        elif name == "timeout":
            plain = _after_options(after, _TIMEOUT_VALUES)[1:]  # the duration
        elif name == "uv" and _after_options(after, _UV_VALUES)[:1] == ["run"]:
            plain = _after_options(_after_options(after, _UV_VALUES)[1:], _UV_VALUES)
        elif name == "git":
            return [name, *_after_options(after, _GIT_VALUES)]
        else:
            return [name, *after]
    return []


def _refused_prefix(command: str, shell_around: bool = False) -> str | None:
    """The refused command (``DENIED_TOOLS``) the check holds, or None.

    It looks through what plainly stands around a command (see ``_plain_command`` and
    ``sh -c``), not into a script, ``python -c`` or ``eval``. The lines of a here-document
    count when a command of the check is a shell, or ``shell_around`` says one runs it.
    ValueError (or RecursionError) when the command cannot be read.
    """
    import re

    from goals import run_command  # it imports this module

    if "\\\n" in command:  # also in a script a shell is given, once it is dequoted
        raise ValueError("a backslash-newline joins lines")
    rules = [re.fullmatch(r"Bash\((.+):\*\)", rule) for rule in run_command.DENIED_TOOLS]
    prefixes = [rule[1] for rule in rules if rule]
    pieces = _commands_in(command)[0]
    judged = [_plain_command(_words(p)) for p in pieces if not isinstance(p, _BodyLine)]
    if shell_around or any(w and w[0] in _SHELLS | {"eval", "source", "."} for w in judged):
        bodies = {p.source for p in pieces if isinstance(p, _BodyLine)}
        if any(_BASH_FORM.search(body) for body in bodies):
            raise ValueError("a here-document a shell runs holds what bash reads otherwise")
        judged += [_plain_command(_words(p)) for p in pieces if isinstance(p, _BodyLine)]
    for words in judged:
        if words[:1] and words[0] in _BASH_WORDS:
            raise ValueError(f"{words[0]} is read otherwise by bash than by this screen")
        if words[1:2] == ["()"] or words[1:3] == ["(", ")"]:
            raise ValueError("a function definition hides the commands it runs")
        script = _inline_script(words) if words and words[0] in _SHELLS else None
        refused = _refused_prefix(script, shell_around=True) if script else None
        if refused:
            return refused
        for prefix in prefixes:
            if words[: len(prefix.split())] == prefix.split():
                return prefix
    return None


def check_refusal(command: str) -> str:
    """Why an unattended run refuses to run this command, or "" when it may run it.

    A backslash-newline anywhere is refused before anything is read: a shell joins the
    lines, so it can make one form out of two halves the screen judges apart, and a
    recorded check never needs one (one line works).
    """
    return screen_refusal(command) if unattended_run() else ""


def screen_refusal(command: str) -> str:
    """What ``check_refusal`` says of this command in an unattended run, asked in any run."""
    unreadable = (
        "refused: the command cannot be read, so it cannot be held to the refused list "
        "in an unattended run"
    )
    if "\\\n" in command:
        return f"{unreadable} (it has a backslash-newline: write the check on one line)"
    try:
        refused = _refused_prefix(command)
    except (ValueError, RecursionError):
        return unreadable
    return f"refused: {refused} is not allowed in an unattended run" if refused else ""


def _run_check(command: str, cwd: Path, timeout: int, *, pipefail: bool = False):
    """``subprocess.run`` for one check, but a timeout or an interrupt stops its whole tree.

    Killing the shell alone would leave what it started running. The check stays in
    the caller's process group, because an unattended run stops a session by its group.
    POSIX only; elsewhere just the one process is killed. With ``pipefail`` the command
    runs under ``bash -o pipefail``, so a pipe fails when any part of it fails; without
    bash it is not run (``_CheckRefused``).
    """
    import subprocess

    refusal = check_refusal(command)
    if refusal:
        raise _CheckRefused(refusal)
    args: str | list[str] = command
    if pipefail:
        bash = shutil.which("bash")
        if bash is None:
            raise _CheckRefused(f"could not run: {NO_BASH}")
        args = [bash, "-o", "pipefail", "-c", command]
    env = {**os.environ, IN_CHECK_ENV: "1"}  # see refuse_inside_a_check
    options = {"shell": not pipefail, "cwd": cwd, "text": True, "errors": "replace", "env": env}
    if os.name != "posix":
        return subprocess.run(args, capture_output=True, timeout=timeout, **options)
    pipe = subprocess.PIPE
    with subprocess.Popen(args, stdout=pipe, stderr=pipe, **options) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            # The output is not read any more: a process that left the tree may hold the pipe.
            _stop_tree(proc)
            raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _stop_tree(proc) -> None:
    """Kill the process and all its descendants, and wait up to 2 seconds for them to go.

    They are frozen first, until a listing shows no new one, so the tree cannot grow
    meanwhile. A process that left the tree before (its parent ended, so it now belongs
    to pid 1) is not found; it is still in the caller's group, which ends with the session.
    """
    import signal
    import subprocess
    import time

    if proc.returncode is not None:
        return  # already reaped: its pid may be another process by now
    found: list[int] = []
    try:
        for _ in range(5):
            new = [pid for pid in _process_tree(proc.pid) if pid not in found]
            if not new:
                break
            found += new
            for pid in new:
                _signal(pid, signal.SIGSTOP)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # no listing: kill the process itself and what is known so far
    finally:
        for pid in found:
            _signal(pid, signal.SIGKILL)
        proc.kill()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        proc.poll()  # reaps it
        if proc.returncode is not None and not any(_signal(pid, 0) for pid in found):
            break
        time.sleep(0.02)


def _signal(pid: int, number: int) -> bool:
    """Send a signal; False when the process has ended. One that may not be signalled is
    still there."""
    try:
        os.kill(pid, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _process_tree(root: int) -> list[int]:
    """The pid and all its descendants in one ``ps`` listing, parents first."""
    import subprocess

    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid="],
        capture_output=True,
        text=True,
        env={"PATH": "/bin:/usr/bin"},
        timeout=10,
        check=True,
    ).stdout
    parents: dict[int, int] = {}
    for line in listing.splitlines():
        pid, parent = line.split()
        parents[int(pid)] = int(parent)
    tree = [root] if parents.get(root) == os.getpid() else []
    for known in tree:  # grows while it is read
        tree += [
            pid
            for pid, parent in parents.items()
            if parent == known and pid > 1 and pid != os.getpid() and pid not in tree
        ]
    return tree


def run_check(
    command: str, cwd: Path, timeout: int | None = None, *, pipefail: bool = False
) -> dict:
    """Run one command in ``cwd`` and report what really happened.

    The one way the engine proves anything: ``ran``/``passed`` come from the exit code,
    with the tail of the output and a hash of all of it. Used for phase verifications,
    for a goal's preconditions and for the rerun of recorded checks. It runs through
    ``_run_check``, so an unattended run refuses what it must not run (that command did
    not run and did not pass, and the refusal is its output), a timeout stops the whole
    process tree, and output that is not valid text can't crash it. ``pipefail`` (for
    preconditions) runs it under ``bash -o pipefail``.
    """
    timeout = CHECK_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        proc = _run_check(command, cwd, timeout, pipefail=pipefail)
        ran, passed = True, proc.returncode == 0
        full_output = proc.stdout + proc.stderr
        output = full_output.strip()[-600:]
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        ran, passed, output = True, False, f"timed out after {timeout}s"
        full_output = output
        exit_code = None
    except _CheckRefused as exc:
        ran, passed, output = False, False, str(exc)
        full_output = output
        exit_code = None
    except OSError as exc:
        # The command never started (e.g. missing/moved worktree): it did not
        # run, so it cannot count as an executed check.
        ran, passed, output = False, False, f"could not run: {exc}"
        full_output = output
        exit_code = None
    return {
        "ran": ran,
        "passed": passed,
        "output_excerpt": output,
        "ran_at": utc_now(),
        "exit_code": exit_code,
        "output_sha256": text_sha256(full_output),
    }


def verify_phase(
    cwd: Path, phase_id: str, *, timeout: int | None = None, inputs: Sequence[str] = ()
) -> list[dict]:
    """Run the phase's automated verifications and record the real results.

    This is what makes trust un-fakeable: the *engine* runs each ``auto``
    verification's command in the goal worktree and writes ran/passed from the
    actual exit code. The agent cannot assert a pass — it can only declare a
    command, which this executes. Commands run in the worktree; route anything
    networked or destructive through the permission policy before relying on it.

    ``inputs`` are files every check of this run reads, on top of those each check
    declares. Their hashes are taken before the check runs, and they stay with the
    check, so a later run hashes them again.

    A check an unattended run refuses is not run. One the engine ran before on this
    evidence keeps that result, as it was, and says why it was ``refused`` beside it; but
    not once an input of it, or any changed file of the phase, has moved since. A verify
    that refuses a check keeps the hashes on record for the changed files, so the audit
    still shows what moved since they were taken.
    """
    from goals.audit import _artifact_mismatches  # core imports a view only when it runs

    refuse_inside_a_check(f"goals phase verify {phase_id}")
    snapshot = load_active_snapshot(cwd)
    phase = _find_phase(snapshot, phase_id)
    if phase.evidence is None:
        raise GoalsError(
            f"No evidence recorded for {phase_id}. Record evidence with verifications first."
        )
    refuse_repeated_verification_ids(phase.evidence)
    worktree = Path(snapshot.topology.worktree_path)
    auto = [
        v
        for v in phase.evidence.verifications
        if v.kind == "auto" and v.command.strip()
    ]
    if not auto:
        raise GoalsError(
            f"{phase_id} has no automated verifications to run. Add at least one "
            "`auto` verification with a runnable command, then verify."
        )
    # Those the checks declare too: evidence can have been recorded before this was refused.
    for raw in [*inputs, *(path for v in auto for path in v.inputs)]:
        refusal = goals_record_refusal(worktree, raw)
        if refusal:
            raise GoalsError(refusal)
    for raw in inputs:
        _, why = resolve_input(worktree, raw)
        if why:
            raise GoalsError(
                f"--input {raw}: {why}. An input is a file inside {worktree}, named relative to it."
            )
    refusals = {v.verification_id: check_refusal(v.command) for v in auto}
    refused = any(refusals.values())
    # The hashes of changed files are the phase's, not a check's: one that moved voids all.
    moved = next(
        (
            f"changed file `{found.path}` does not match its record ({found.reason})"
            for found in (_artifact_mismatches(snapshot, worktree) if refused else [])
            if found.phase_id == phase_id
        ),
        "",
    )
    results: list[dict] = []
    for v in auto:
        refusal, dropped = refusals[v.verification_id], ""
        if refusal and v.ran:  # only the engine sets ``ran``, and new evidence clears it
            why = moved or stale_reason(v, worktree)
            if not why:
                kept = v.model_dump(exclude={"covers", "kind", "command", "rationale"})
                results.append({**kept, "refused": refusal})
                continue
            dropped = (
                f"; its earlier result no longer counts, because {why}: replace the check, or "
                f"run `goals phase verify {phase_id}` in a watched session"
            )
        paths = list(dict.fromkeys([*v.inputs, *inputs]))
        hashes = input_hashes(worktree, paths)
        result = run_check(v.command, worktree, timeout)
        results.append(
            {
                "verification_id": v.verification_id,
                **result,
                "output_excerpt": result["output_excerpt"] + dropped,
                "inputs": paths,
                "input_sha256": hashes,
            }
        )
    on_record = {a.path: a for a in phase.evidence.artifacts} if refused else {}
    artifacts = [
        on_record.get(a.path, a) for a in _hash_evidence_artifacts(worktree, phase.evidence)
    ]
    event = Event(
        goal_id=snapshot.goal_id,
        event_type=EventType.PHASE_VERIFIED,
        payload={
            "phase_id": phase_id,
            "proof_revision": phase.proof_revision,
            "verifications": results,
            "artifacts": [artifact.model_dump() for artifact in artifacts],
        },
    )
    updated = append_event(cwd, event)
    if _find_phase(updated, phase_id).proof_revision != event.event_id:
        raise GoalsError(
            f"{phase_id}'s evidence changed while the checks ran, so their results were not "
            f"recorded. Run `goals phase verify {phase_id}` again."
        )
    return results


def _check_preconditions(
    cwd: Path, snapshot: GoalSnapshot, phase_id: str
) -> list[PreconditionResult]:
    """Run the goal's preconditions and record what each one's exit code said.

    Each runs under ``bash -o pipefail``, so a pipe fails when any part of it fails; write
    one that cuts no part short (`head -1 data.csv`, `test -s data.csv`), see
    ``goals.gates.SIGPIPE_EXIT``. Without bash nothing is run or recorded: the command that
    asked stops here.
    """
    if not snapshot.preconditions:
        return []
    if shutil.which("bash") is None:
        raise GoalsError(f"{NO_BASH} Install bash or put it on PATH, then run this again.")
    worktree = Path(snapshot.topology.worktree_path)
    results = []
    for precondition in snapshot.preconditions:
        run = run_check(precondition.command, worktree, pipefail=True)
        results.append(
            PreconditionResult(
                precondition_id=precondition.precondition_id,
                command_sha256=text_sha256(precondition.command),
                passed=run["passed"],
                exit_code=run["exit_code"],
                output_sha256=run["output_sha256"],
            )
        )
    append_event(
        cwd,
        Event(
            goal_id=snapshot.goal_id,
            event_type=EventType.PRECONDITIONS_CHECKED,
            payload={"phase_id": phase_id, "results": [r.model_dump() for r in results]},
        ),
    )
    return results


@dataclass(frozen=True)
class RerunReport:
    """One pass over a goal's recorded checks."""

    results: list[RerunResult]
    not_rechecked: list[SkippedCheck]  # the pass's time cap was reached first, or `refused`
    state_checks: list[SkippedCheck]  # they only ask Goals about the goal: never run again
    # Not run because an unattended run refuses their commands (also in `not_rechecked`):
    # a refusal says nothing about the check, so it is neither a pass nor a failure.
    refused: list[SkippedCheck] = field(default_factory=list)
    cap_seconds: float = 0.0  # the time cap this pass ran under
    cap_warning: str = ""  # why GOALS_RERUN_CAP_SECONDS was ignored, if it was

    @property
    def failed(self) -> list[tuple[str, str]]:
        return [(r.phase_id, r.verification_id) for r in self.results if not r.passed]


def resolve_rerun_cap() -> tuple[float, str]:
    """The time cap of one rerun, and a warning when ``GOALS_RERUN_CAP_SECONDS`` was ignored.

    The variable may only raise the cap; a lower value, or one that is not a number, is
    ignored (see ``RERUN_CAP_ENV``).
    """
    default = DEFAULT_RERUN_CAP_SECONDS
    raw = os.environ.get(RERUN_CAP_ENV, "").strip()
    if not raw:
        return default, ""
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= default:
        return value, ""
    return default, (
        f"Warning: {RERUN_CAP_ENV}={' '.join(raw.split())[:40]} was ignored: it can only "
        f"raise the rerun's time cap above {default:g} s, so the rerun used {default:g} s."
    )


def rerun_checks(cwd: Path, *, also: str = "", preconditions_for: str = "") -> RerunReport:
    """Run again every passing check of every accepted phase, and record what happened.

    This needs nothing from the agent: a check that passed once and fails now takes the
    phase's proof with it, whether or not anyone declared the file that changed. ``also``
    names a phase that is not accepted yet (the one being reviewed or accepted).
    ``preconditions_for`` names a phase to run the goal's preconditions for in the same
    pass, and record them on (the finishing accept and `goals finish` use the last phase).

    One pass at a time per goal, so a check that itself asks for a rerun can't recurse.
    """
    goal_dir = active_goal_dir(cwd)
    try:
        with hold_lock(goal_dir / "rerun", started_at=utc_now()):
            report = _rerun_checks(cwd, also)
            if preconditions_for:
                _check_preconditions(cwd, load_active_snapshot(cwd), preconditions_for)
            return report
    except LockError as exc:
        raise GoalsError(f"A rerun of this goal's checks is already running: {exc}") from exc


def _rerun_checks(cwd: Path, also: str) -> RerunReport:
    snapshot = load_active_snapshot(cwd)
    worktree = Path(snapshot.topology.worktree_path)
    (cap, cap_warning), started = resolve_rerun_cap(), time.monotonic()
    outcomes: dict[str, dict | None] = {}  # each command runs once; None: the cap cut it
    report = RerunReport([], [], [], cap_seconds=cap, cap_warning=cap_warning)
    for phase in snapshot.phases:
        if phase.evidence is None or (
            phase.status != PhaseStatus.ACCEPTED and phase.phase_id != also
        ):
            continue
        for v in phase.evidence.verifications:
            if v.kind != "auto" or not v.command.strip() or not (v.ran and v.passed):
                continue
            check = SkippedCheck(
                phase.phase_id, v.verification_id, phase.proof_revision, text_sha256(v.command)
            )
            if reads_goal_state(v.command):
                report.state_checks.append(check)
                continue
            if check_refusal(v.command):
                report.not_rechecked.append(check)
                report.refused.append(check)
                continue
            if v.command not in outcomes:
                left = cap - (time.monotonic() - started)
                outcomes[v.command] = _run_within(v.command, worktree, left)
            run = outcomes[v.command]
            if run is None:
                report.not_rechecked.append(check)
                continue
            report.results.append(
                RerunResult(
                    phase_id=phase.phase_id,
                    proof_revision=phase.proof_revision,
                    verification_id=v.verification_id,
                    passed=run["passed"],
                    exit_code=run["exit_code"],
                    output_sha256=run["output_sha256"],
                )
            )
    if report.results or report.not_rechecked or report.state_checks:
        append_event(
            cwd,
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.CHECKS_RERUN,
                payload={
                    "results": [r.model_dump() for r in report.results],
                    "not_rechecked": [check._asdict() for check in report.not_rechecked],
                    "state_checks": [check._asdict() for check in report.state_checks],
                    "refused": [check._asdict() for check in report.refused],
                    "cap_seconds": cap,
                },
            ),
        )
    return report


def _run_within(command: str, worktree: Path, seconds_left: float) -> dict | None:
    """``run_check`` inside what is left of the pass, or None when that was not enough."""
    if seconds_left <= 0:
        return None
    timeout = min(CHECK_TIMEOUT_SECONDS, seconds_left)
    run = run_check(command, worktree, timeout)
    if run["ran"] and run["exit_code"] is None and timeout < CHECK_TIMEOUT_SECONDS:
        return None  # stopped by the pass's cap, not by its own timeout: not a failure
    return run


@dataclass(frozen=True)
class Approval:
    """Where the latest question of a rule-lifting checkpoint stands (``approval_on_record``)."""

    asked_at: str = ""  # the current question, or "" when there is none to answer
    answer: str = ""  # "yes", "no", or "" while it waits
    verified: bool = False  # a yes on the user's recorded reply, not a terminal yes
    consumed: bool = False  # a change of kind already used this yes


_DENIALS = {"waived", "blocked"}


def approval_on_record(
    events: Sequence[Event], checkpoint_id: str, *, phase_id: str = ""
) -> Approval:
    """The one replay of a rule-lifting approval (``change-kind``, ``not-rechecked``).

    In log order. A question is a record that asks the user (``asks_the_user``: not
    closed, and needs_user or an asked_at) whose (phase, asked_at) was never seen: it
    becomes the current question with no answer, and every earlier one is superseded for
    good; for change-kind, so is the current one when the goal becomes research again. A
    record about a superseded question is ignored. For the current question (same phase,
    and its asked_at or none) the answer only moves toward no: the first passed record
    decides while there is no answer, yes only on a user reply recorded after the question
    first appeared and not used by an earlier yes, or (never in an unattended run) with
    ``--unverified``, a yes that is not verified; a waived or blocked record makes it no
    for good. Later passed records and edits change nothing. For change-kind, a relabel to
    build uses the yes up. ``phase_id`` keeps only that phase's records.
    """
    relabels = checkpoint_id == CHANGE_KIND_CHECKPOINT
    seen: set[tuple[str, str]] = set()
    current: tuple[str, str, int] | None = None  # (phase, asked_at, log position)
    answer, verified, consumed = "", False, False
    used: set[str] = set()  # replies an earlier yes rested on
    replies: dict[str, int] = {}  # reply id -> its log position
    for position, event in enumerate(events):
        payload = event.payload
        if event.event_type == EventType.USER_MESSAGE_RECORDED:
            replies.setdefault((payload.get("message") or {}).get("message_id", ""), position)
            continue
        if relabels and (
            event.event_type == EventType.DECISION_AT_STAKE_RECORDED
            or (event.event_type == EventType.GOAL_KIND_RECORDED and payload.get("kind") == "research")
        ):
            current, answer = None, ""  # a yes was about an earlier state of the goal
            continue
        if relabels and event.event_type == EventType.GOAL_KIND_RECORDED:
            consumed = consumed or answer == "yes"
            continue
        if event.event_type != EventType.PHASE_CHECKPOINT_RECORDED:
            continue
        checkpoint = payload.get("checkpoint") or {}
        where = payload.get("phase_id", "")
        if checkpoint.get("checkpoint_id") != checkpoint_id or (phase_id and where != phase_id):
            continue
        status, asked_at = str(checkpoint.get("status", "")), checkpoint.get("asked_at") or ""
        asking = asks_the_user(status, bool(checkpoint.get("needs_user")) or bool(asked_at))
        if asking and (where, asked_at) not in seen:
            seen.add((where, asked_at))
            current, answer, verified, consumed = (where, asked_at, position), "", False, False
            continue
        if current is None or where != current[0] or asked_at not in ("", current[1]):
            continue  # about a superseded question
        if status in _DENIALS:
            answer, verified = "no", False  # a yes can still become a no, never back
        elif status == "passed" and not answer:
            reply = checkpoint.get("user_message_id") or ""
            replied = bool(reply) and reply not in used and replies.get(reply, -1) > current[2]
            terminal = not reply and bool(checkpoint.get("unverified")) and not unattended_run()
            answer, verified = ("yes" if replied or terminal else "no"), replied
            if replied:
                used.add(reply)
    if current is None:
        return Approval()
    return Approval(current[1], answer, verified, consumed)


def held_to_research(snapshot: GoalSnapshot) -> bool:
    """Whether the goal is held to the research rules: recorded as research, or naming a
    decision with no kind recorded. Calling it build then needs the user's yes."""
    return snapshot.kind == "research" or (
        bool(snapshot.decision_at_stake.strip()) and not snapshot.kind_recorded
    )


def build_relabel_check(cwd: Path) -> tuple[str, str]:
    """``(refusal, note)`` for calling this goal a build goal: why it can't be done without
    the user, or "", and what to say about the yes that allows it, or "".

    A research goal must name the decision its answer supports; switching it to build
    would drop that rule, so only the user's yes to the latest change-kind question, put
    since the goal last became research and not used up, allows it (``approval_on_record``).
    """
    snapshot = load_active_snapshot(cwd)
    if not held_to_research(snapshot):
        return "", ""
    events = EventStore(active_goal_dir(cwd)).read_events()
    approval = approval_on_record(events, CHANGE_KIND_CHECKPOINT)
    if approval.answer == "yes" and not approval.consumed:
        note = "" if approval.verified else f"This change of kind was accepted, {TERMINAL_CONFIRMATION}."
        return "", note
    phase_id = snapshot.current_phase or snapshot.phases[0].phase_id
    record = f"goals checkpoint record {phase_id} {CHANGE_KIND_CHECKPOINT}"
    return (
        "This goal asks for an answer (it was recorded as research, or names a decision), so "
        "calling it a build goal would drop the rule that the answer names its decision. Only "
        f"the user can change that: run `{record} --kind approval --status needs_user --title "
        '"Treat this as a build goal?"`, ask them and end your turn; on their yes run '
        f"`{record} --status passed`, then `goals assess kind build` again. {APPROVAL_ROUTE}",
        "",
    )


def replaced_precondition_notes(cwd: Path, limit: int = 5) -> list[str]:
    """One note per precondition that ``--id`` gave another command or question: each
    earlier version's command hash, question and last result. A replacement is allowed (a
    precondition is optional), but it is never silent, since a failing one could be swapped
    for one that cannot fail. Every earlier version that did not pass is listed, never cut;
    passes fill up to ``limit``."""
    versions: dict[str, list[dict]] = {}  # id -> its versions, oldest first
    for event in EventStore(active_goal_dir(cwd)).read_events():
        if event.event_type == EventType.PRECONDITION_RECORDED:
            item = event.payload.get("precondition") or {}
            version = {
                "command_sha256": text_sha256(item.get("command", "")),
                "question": " ".join(str(item.get("question", "")).split()),
                "result": None,
                "phase_id": "",
            }
            known = versions.setdefault(item.get("precondition_id", ""), [])
            same = ("command_sha256", "question")
            if not known or any(known[-1][key] != version[key] for key in same):
                known.append(version)
        elif event.event_type == EventType.PRECONDITIONS_CHECKED:
            for item in event.payload.get("results", []):
                known = versions.get(item.get("precondition_id", ""))
                # A result belongs to the version on record when it ran, if it ran that command.
                if known and known[-1]["command_sha256"] == item.get("command_sha256"):
                    known[-1]["result"] = item
                    known[-1]["phase_id"] = event.payload.get("phase_id", "")
    notes = []
    for pid, known in versions.items():
        earlier = known[:-1]
        if not earlier:
            continue
        ran = [version for version in earlier if version["result"] is not None]
        failed = [version for version in ran if not version["result"].get("passed")]
        passed = [version for version in ran if version["result"].get("passed")]
        listed = failed + passed[: max(0, limit - len(failed))]
        shown = [
            f'sha256 {v["command_sha256"][:12]} (for "{_shown(v["question"])}"; {_last_result(v)})'
            for v in listed
        ]
        if len(ran) > len(listed):
            hidden = sum(version not in listed for version in failed)  # 0: all are listed
            shown.append(f"{len(ran) - len(listed)} more that ran, {hidden} of which failed")
        if len(earlier) > len(ran):
            shown.append(f"{len(earlier) - len(ran)} that never ran")
        notes.append(
            f'Note: precondition {pid} (now for "{_shown(known[-1]["question"])}") was replaced; its '
            f"earlier version(s): {', '.join(shown)}."
        )
    return notes


def _last_result(version: dict) -> str:
    result, phase_id = version["result"], version["phase_id"]
    if result.get("passed"):
        return f"last passed in {phase_id}"
    if result.get("exit_code") is not None:
        return f"last failed with exit code {result['exit_code']} in {phase_id}"
    return f"last gave no exit code in {phase_id}"


def _skipped_check(item: dict) -> SkippedCheck:
    return SkippedCheck(*(item.get(field, "") for field in SkippedCheck._fields))


def last_state_checks(cwd: Path) -> list[SkippedCheck]:
    """The checks the latest rerun left out because they only ask Goals about the goal."""
    for event in reversed(EventStore(active_goal_dir(cwd)).read_events()):
        if event.event_type == EventType.CHECKS_RERUN:
            return [_skipped_check(item) for item in event.payload.get("state_checks", [])]
    return []


def unrechecked_by_question(
    events: Sequence[Event], phase_id: str
) -> dict[str, set[SkippedCheck]]:
    """For each time the user was asked about skipped checks on ``phase_id`` (the question's
    ``asked_at``), the checks the latest rerun had skipped by then."""
    listed: set[SkippedCheck] = set()
    asked: dict[str, set[SkippedCheck]] = {}
    for event in events:
        if event.event_type == EventType.CHECKS_RERUN:
            listed = {_skipped_check(item) for item in event.payload.get("not_rechecked", [])}
        elif (
            event.event_type == EventType.PHASE_CHECKPOINT_RECORDED
            and event.payload.get("phase_id") == phase_id
        ):
            checkpoint = event.payload.get("checkpoint") or {}
            if (
                checkpoint.get("checkpoint_id") == NOT_RECHECKED_CHECKPOINT
                and checkpoint.get("asked_at")
            ):
                asked.setdefault(checkpoint["asked_at"], listed)
    return asked


def accepted_unrechecked(cwd: Path, snapshot: GoalSnapshot) -> dict[SkippedCheck, bool]:
    """The checks the rerun left out that may be finished without, each with True when the
    user's recorded reply says so and False when that is not verified.

    The user's yes to the latest not-rechecked question of the last phase
    (``approval_on_record``) covers the checks the last rerun had left out when that
    question was put to them, as they were then (their command and evidence), and no
    others. A new question (the run's undo asks again) waits for its own answer.
    """
    last = snapshot.phases[-1].phase_id
    events = EventStore(active_goal_dir(cwd)).read_events()
    approval = approval_on_record(events, NOT_RECHECKED_CHECKPOINT, phase_id=last)
    if approval.answer != "yes":
        return {}
    listed = unrechecked_by_question(events, last).get(approval.asked_at, ())
    return {check: approval.verified for check in listed}


def state_checks_note(checks: Sequence[SkippedCheck]) -> str:
    """Listed wherever a goal finishes: these were not run again, and need no yes."""
    if not checks:
        return ""
    return (
        f"Note: {len(checks)} check(s) were not run again, because each only asks Goals about "
        f"the goal's own state: {check_names(checks)}."
    )


def rerun_notes(rerun: RerunReport, agreed: Mapping[SkippedCheck, bool]) -> list[str]:
    """What a rerun left out and a review does not block on: said, never silent."""
    notes = []
    skipped = [check for check in rerun.not_rechecked if check in agreed]
    if skipped:
        how = (
            "the user agreed to finish without them"
            if all(agreed[check] for check in skipped)
            else f"finishing without them was accepted, {TERMINAL_CONFIRMATION}"
        )
        notes.append(
            f"Note: {len(skipped)} check(s) were not rechecked, and {how}: "
            f"{check_names(skipped)}."
        )
    if rerun.state_checks:
        notes.append(state_checks_note(rerun.state_checks))
    if rerun.cap_warning:
        notes.append(rerun.cap_warning)
    return notes


def _refuse_finishing(
    cwd: Path, snapshot: GoalSnapshot, phase_id: str, rerun: RerunReport
) -> None:
    """Refuse the accept that would finish the goal while its rerun leaves something open:
    a check that failed, was not rechecked or has a changed input, in any phase, or a
    precondition that does not pass now."""
    open_findings = rerun_findings(
        snapshot,
        rerun.not_rechecked,
        accepted_unrechecked(cwd, snapshot),
        finishing=phase_id,
        refused=rerun.refused,
        worktree=Path(snapshot.topology.worktree_path),
    )
    open_findings += precondition_findings(snapshot, accepting=phase_id)
    if open_findings:
        raise GoalsError(
            f"{phase_id} can't be accepted: this accept would finish the goal. "
            + " ".join(finding.message for finding in open_findings)
        )


def emit_dashboard(cwd: Path, *, health=None) -> Path:
    from goals.projections import emit_dashboard as _emit_dashboard

    return _emit_dashboard(cwd, health=health)


def emit_architecture(cwd: Path) -> Path:
    from goals.projections import emit_architecture as _emit_architecture

    return _emit_architecture(cwd)


def write_workflow_gitignore(repo: Path) -> None:
    path = git_path(repo, "info/exclude")
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    rules = [".agent-workflow/goals/", ".agent-workflow/self-evolution/", ".goals-worktrees/"]
    missing = [rule for rule in rules if rule not in existing.splitlines()]
    if missing:
        suffix = "\n".join(["", "# Goals local state", *missing, ""])
        atomic_write_text(path, existing.rstrip() + suffix)


def _hash_evidence_artifacts(worktree: Path, evidence: Evidence) -> list[EvidenceArtifact]:
    artifacts: list[EvidenceArtifact] = []
    for raw in evidence.changed_files:
        artifact = _hash_evidence_artifact(worktree, raw)
        if artifact is not None:
            artifacts.append(artifact)
    return artifacts


def _hash_evidence_artifact(worktree: Path, raw: str) -> EvidenceArtifact | None:
    raw = raw.strip()
    if not raw:
        return None
    resolved, why = resolve_input(worktree, raw)
    if resolved is None:
        return EvidenceArtifact(path=raw, missing=why == "missing", error=why)
    try:
        sha256, size_bytes = file_sha256(resolved), resolved.stat().st_size
    except OSError:
        return EvidenceArtifact(path=raw, error="cannot be read")
    return EvidenceArtifact(path=raw, sha256=sha256, size_bytes=size_bytes, hashed_at=utc_now())


def _ensure_repo(cwd: Path, new_project: Path | None) -> Path:
    if new_project is None:
        return git_root(cwd)
    new_project.mkdir(parents=True, exist_ok=True)
    subprocess_args = [["git", "init"]]

    for args in subprocess_args:
        subprocess.run(
            args, cwd=new_project, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    readme = new_project / "README.md"
    if not readme.exists():
        readme.write_text(f"# {new_project.name}\n\nCreated with Goals.\n")
    gitignore = new_project / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(".agent-workflow/goals/\n.goals-worktrees/\n")
    subprocess.run(["git", "add", "README.md", ".gitignore"], cwd=new_project, check=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initialize workspace"],
        cwd=new_project,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return new_project.resolve()


def refuse_repeated_verification_ids(evidence: Evidence) -> None:
    """Raise when two checks share an id: results are matched to checks by id.

    Not a model validator, because older logs that repeat an id must still load.
    """
    ids = [v.verification_id for v in evidence.verifications]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise GoalsError(
            f"The evidence repeats these verification ids: {', '.join(repeated)}. "
            "Give each check its own verification_id, then record the evidence again."
        )


def _find_phase(snapshot: GoalSnapshot, phase_id: str) -> Phase:
    phase = next(
        (candidate for candidate in snapshot.phases if candidate.phase_id == phase_id), None
    )
    if phase is None:
        valid = ", ".join(p.phase_id for p in snapshot.phases) or "none"
        raise GoalsError(f"Unknown phase: {phase_id}. Valid phases: {valid}.")
    return phase
