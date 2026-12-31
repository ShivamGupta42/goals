from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from goals.checkpoint_workflows import confirmation_lines, not_rechecked_note
from goals.discovery_notes import render_wants_offer
from goals.handoff import left_off_lines
from goals.health import GoalHealthReport, build_goal_health
from goals.loop_builder import load_design, profile_root_for_loop_path, to_snapshot
from goals.mode_a import ModeAAdapter, build_mode_a_plan
from goals.projections import emit_dashboard, export_goal, refresh_goal_outputs
from goals.proof_summary import render_proof_line
from goals.storage import EventStore, GoalsError
from goals.models import (
    ArchitectureCheckReport,
    CapabilityCheckReport,
    CurrentCheckpointBrief,
    GateFinding,
    GoalBrief,
    GoalIssueReport,
    GoalSnapshot,
    GoalStatus,
    MergeReadinessReport,
    ModeAPlan,
    PhaseStatus,
    PortableExport,
)
from goals.gates import check_names, precondition_findings, rerun_findings
from goals.git_ops import GIT_ALONE, NO_CARRY_OVER, git_in, goals_in, untracked_paths
from goals.runtime import (
    active_goal_dir,
    GOALS_METADATA_PREFIXES,
    RerunReport,
    accepted_unrechecked,
    claim_worktree,
    create_goal,
    load_active_snapshot,
    refuse_inside_a_check,
    replaced_precondition_notes,
    rerun_checks,
)
from goals.user_memory import build_goal_memory_digest


@dataclass(frozen=True)
class WorkflowStart:
    snapshot: GoalSnapshot
    plan: ModeAPlan
    dashboard_path: Path
    left_behind: tuple[str, ...] = ()  # untracked files that stayed in the main checkout


@dataclass(frozen=True)
class WorkflowNext:
    snapshot: GoalSnapshot
    plan: ModeAPlan
    dashboard_path: Path


@dataclass(frozen=True)
class WorkflowCheck:
    snapshot: GoalSnapshot
    dashboard_path: Path
    health: GoalHealthReport
    brief: GoalBrief
    checkpoint: CurrentCheckpointBrief
    issues: GoalIssueReport
    merge: MergeReadinessReport
    architecture: ArchitectureCheckReport
    capability: CapabilityCheckReport
    registry_count: int
    portable_path: Path | None = None
    rerun: RerunReport | None = None  # only when the recorded checks were run again
    rerun_open: tuple[GateFinding, ...] = ()  # what the rerun leaves against finishing
    replaced_preconditions: tuple[str, ...] = ()  # information, never a problem
    not_rechecked_note: str = ""  # the checks a waiting not-rechecked question is about

    @property
    def passed(self) -> bool:
        return self.health.passed and not self.rerun_open


@dataclass(frozen=True)
class WorkflowView:
    snapshot: GoalSnapshot
    dashboard_path: Path
    architecture_path: Path
    portable_path: Path


@dataclass(frozen=True)
class WorkflowFinish:
    snapshot: GoalSnapshot
    check: WorkflowCheck
    export: PortableExport
    memory_digest: str = ""
    replaced_preconditions: tuple[str, ...] = ()  # said, never silent

    @property
    def passed(self) -> bool:
        phases_accepted = all(phase.status == PhaseStatus.ACCEPTED for phase in self.snapshot.phases)
        return self.snapshot.status == GoalStatus.COMPLETE and phases_accepted and self.check.passed


def start_workflow(
    objective: str,
    cwd: Path,
    *,
    agent: ModeAAdapter = "auto",
    autonomy: str = "standard",
    why: str = "",
    new_project: Path | None = None,
    workspace: str = "auto",
    loop: Path | None = None,
    profile_root: Path | None = None,
    budget_required: bool = True,
) -> WorkflowStart:
    phases = None
    definition_of_done = None
    if loop is not None:
        design = load_design(loop)
        if not design.phases:
            raise GoalsError("Loop design must include at least one phase before activation.")
        root = profile_root or profile_root_for_loop_path(loop, cwd=cwd)
        loop_snapshot = to_snapshot(design, profile_root=root)
        phases = loop_snapshot.phases
        definition_of_done = loop_snapshot.definition_of_done
        objective = objective or loop_snapshot.objective
        if not objective.strip():
            raise GoalsError("Loop design must include an objective, or pass one to `goals start`.")
        why = why or loop_snapshot.why
    snapshot = create_goal(
        objective,
        cwd,
        autonomy=autonomy,
        why=why,
        new_project=new_project,
        workspace=workspace,  # type: ignore[arg-type]
        phases=phases,
        definition_of_done=definition_of_done,
        allow_untracked=True,  # the start message names what stays behind
        budget_required=budget_required,
    )
    worktree = Path(snapshot.topology.worktree_path)
    repo = Path(snapshot.topology.base_repo)
    left_behind = (
        tuple(untracked_paths(repo, ignored_prefixes=GOALS_METADATA_PREFIXES))
        if worktree != repo
        else ()
    )
    dashboard_path = emit_dashboard(worktree)
    plan = build_mode_a_plan(snapshot, agent)
    return WorkflowStart(
        snapshot=snapshot, plan=plan, dashboard_path=dashboard_path, left_behind=left_behind
    )


def next_workflow(cwd: Path, *, agent: ModeAAdapter = "auto", full: bool = False) -> WorkflowNext:
    claim_worktree(cwd)
    dashboard_path = emit_dashboard(cwd)
    snapshot = load_active_snapshot(cwd)
    worktree = Path(snapshot.topology.worktree_path)
    goal_dir = worktree / ".agent-workflow" / "goals" / snapshot.goal_id
    left_off = left_off_lines(goal_dir, worktree)  # never raises; [] when nothing to say
    plan = build_mode_a_plan(snapshot, agent, full=full, left_off=left_off)
    return WorkflowNext(snapshot=snapshot, plan=plan, dashboard_path=dashboard_path)


def check_workflow(
    cwd: Path, *, refresh: bool = False, rerun: bool = False, finishing: bool = False
) -> WorkflowCheck:
    """``finishing`` (with ``rerun``): the goal's preconditions run again too, as where
    the goal finishes, and one that fails stands against it."""
    if rerun:
        refuse_inside_a_check("goals check --rerun")
    claim_worktree(cwd)
    ran = None
    if rerun:
        last = load_active_snapshot(cwd).phases[-1].phase_id
        ran = rerun_checks(cwd, preconditions_for=last if finishing else "")
    snapshot = load_active_snapshot(cwd)
    worktree = Path(snapshot.topology.worktree_path)
    export = export_goal(cwd) if refresh else None
    health = build_goal_health(snapshot, worktree)
    dashboard_path = emit_dashboard(cwd, health=health)
    return WorkflowCheck(
        snapshot=snapshot,
        dashboard_path=dashboard_path,
        health=health,
        brief=health.brief,
        checkpoint=health.checkpoint,
        issues=health.issues,
        merge=health.merge,
        architecture=health.architecture,
        capability=health.capability,
        registry_count=health.registry_count,
        portable_path=Path(export.markdown_path) if export is not None else None,
        rerun=ran,
        rerun_open=_rerun_open(cwd, snapshot, ran, finishing) if ran is not None else (),
        replaced_preconditions=tuple(replaced_precondition_notes(cwd)),
        not_rechecked_note=not_rechecked_note(
            EventStore(active_goal_dir(cwd)).read_events(), snapshot
        ),
    )


def _rerun_open(
    cwd: Path, snapshot: GoalSnapshot, ran: RerunReport, finishing: bool
) -> tuple[GateFinding, ...]:
    agreed = accepted_unrechecked(cwd, snapshot)
    worktree = Path(snapshot.topology.worktree_path)
    open_findings = rerun_findings(
        snapshot, ran.not_rechecked, agreed, refused=ran.refused, worktree=worktree
    )
    if finishing:
        open_findings += precondition_findings(snapshot)
    return tuple(open_findings)


def _rerun_section(report: WorkflowCheck) -> list[str]:
    ran = report.rerun
    if ran is None:
        return []
    lines = [f"{len(ran.results) - len(ran.failed)} check(s) passed again."]
    if ran.failed:
        lines.append(f"Failed now, so the proof is stale: {check_names(ran.failed)}.")
    capped = [check for check in ran.not_rechecked if check not in ran.refused]
    if capped:
        lines.append(
            f"Time cap ({ran.cap_seconds:g} s) reached, not rechecked: {check_names(capped)}."
        )
    if ran.refused:
        lines.append(
            f"Refused in an unattended run, not rechecked: {check_names(ran.refused)}."
        )
    if ran.state_checks:
        lines.append(
            "Not run again, each only asks Goals about the goal's own state: "
            f"{check_names(ran.state_checks)}."
        )
    if ran.cap_warning:
        lines.append(ran.cap_warning)
    lines += [finding.message for finding in report.rerun_open]
    return ["", "## Rerun Of Recorded Checks", _bullets(lines, empty="")]


def view_workflow(cwd: Path) -> WorkflowView:
    claim_worktree(cwd)
    export, architecture_path, dashboard_path = refresh_goal_outputs(cwd)
    portable_path = Path(export.markdown_path)
    snapshot = load_active_snapshot(cwd)
    return WorkflowView(
        snapshot=snapshot,
        dashboard_path=dashboard_path,
        architecture_path=architecture_path,
        portable_path=portable_path,
    )


def finish_workflow(cwd: Path) -> WorkflowFinish:
    refuse_inside_a_check("goals finish")
    check = check_workflow(cwd, refresh=True, rerun=True, finishing=True)
    export = export_goal(cwd)
    snapshot = load_active_snapshot(cwd)
    try:
        digest = build_goal_memory_digest(snapshot.goal_id)
    except GoalsError:
        digest = ""
    digest += render_wants_offer(snapshot)
    return WorkflowFinish(
        snapshot=snapshot,
        check=check,
        export=export,
        memory_digest=digest,
        replaced_preconditions=tuple(replaced_precondition_notes(cwd)),
    )


def _printable(name: str) -> str:
    """One line, no stray backticks: a file name can hold a newline or a backtick."""
    return "".join(ch if ch.isprintable() and ch != "`" else "?" for ch in name)


def _left_behind_note(names: tuple[str, ...]) -> list[str]:
    if not names:
        return []
    shown = ", ".join(f"`{_printable(name)}`" for name in names[:5])
    more = f" (+{len(names) - 5} more)" if len(names) > 5 else ""
    return [
        "Not copied into the new folder (untracked in your main checkout): "
        f"{shown}{more}. Copy what the goal needs.",
        "",
    ]


def render_start_workflow(report: WorkflowStart) -> str:
    plan = report.plan
    snapshot = report.snapshot
    topology = snapshot.topology
    worktree = Path(topology.worktree_path)
    repo = Path(topology.base_repo)
    agent_label = _agent_label(plan)
    paste_target = _paste_target(plan.adapter)

    is_worktree = worktree != repo
    is_non_git = not topology.base_branch
    if is_worktree:
        location = f"Worktree: `{worktree}` (branch `{topology.branch}`)"
        notice = (
            "Created an isolated worktree so your base checkout stays untouched."
            if topology.base_branch in ("main", "master")
            else "Created an isolated worktree (run several goals in parallel this way)."
        )
        steps = [
            f"1. Work in `{worktree}`. Run each `goals` command as one call from it "
            f"({NO_CARRY_OVER}), git as `{git_in(worktree)} <args>` {GIT_ALONE}, and files "
            "by absolute path.",
            f"2. `{goals_in(worktree, f'goals next --agent {plan.adapter}')}`",
        ]
        tip = (
            "Tip: on macOS, `goals next --agent "
            f"{plan.adapter} | pbcopy` from the worktree copies the handoff."
        )
    else:
        location = (
            f"Working in place: `{worktree}`"
            + (f" (branch `{topology.branch}`)" if not is_non_git else "")
        )
        notice = (
            "No git repository here — working directly with no isolation. "
            "`git init` (one commit) to get worktree isolation and parallel goals."
            if is_non_git
            else f"Working in place on `{topology.branch}` (use --worktree for parallel goals)."
        )
        steps = [f"1. `goals next --agent {plan.adapter}` (no cd needed)"]
        tip = "Tip: use `--worktree` next time to isolate a goal in its own branch."

    return "\n".join(
        [
            "# Goal Started",
            "",
            f"Goal: {snapshot.objective}",
            location,
            f"Dashboard: {_dashboard_link(report.dashboard_path)} (click to open)",
            f"Agent: {agent_label}",
            "",
            notice,
            "",
            *_left_behind_note(report.left_behind),
            "Next:",
            *steps,
            f"{len(steps) + 1}. Paste the output into {paste_target}.",
            "",
            tip,
        ]
    ) + "\n"


def render_check_workflow(report: WorkflowCheck) -> str:
    brief = report.brief
    checkpoint = report.checkpoint
    issues = report.issues
    merge = report.merge
    architecture = report.architecture
    capability = report.capability
    lines = [
        "# Goal Check",
        "",
        f"Goal: {report.snapshot.objective}",
        f"Status: {report.snapshot.status}",
        f"Current phase: {report.snapshot.current_phase or 'none'}",
        f"Waiting on: {brief.waiting_on}",
        f"Overall: {'pass' if report.passed else 'needs attention'}",
        f"Dashboard: {_dashboard_link(report.dashboard_path)} (click to open)",
        "",
        "## Plain-Language Brief",
        brief.summary,
        f"- Progress: {brief.progress}",
        f"- Proof: {brief.proof}",
        *([f"- {brief.proof_mix}"] if brief.proof_mix else []),
        *(f"- {note}" for note in report.replaced_preconditions),
        "",
        "## Next Safe Step",
        checkpoint.next_safe_step,
        "",
        "## Needs The User",
        _bullets(
            [
                *(
                    f"{action.title}: {action.plain_summary} "
                    f"Suggested reply: {action.suggested_reply}"
                    for action in brief.user_actions
                ),
                *([report.not_rechecked_note] if report.not_rechecked_note else []),
            ],
            empty="Nothing important is waiting on the user.",
        ),
        *_confirmation_section(report.snapshot),
        *_rerun_section(report),
        "",
        "## Agent Can Do",
        _bullets(
            [
                f"{action.title}: {action.suggested_reply or action.plain_summary}"
                for action in brief.agent_actions[:6]
            ],
            empty="No agent-side repair action is currently suggested.",
        ),
        "",
        "## Blocking Signals",
        _bullets(_issue_lines(issues), empty=issues.summary),
        "",
        "## Merge Readiness",
        f"Overall: {'pass' if merge.passed else 'needs attention'}",
        _bullets(_merge_lines(merge), empty=merge.summary),
        "",
        "## Architecture",
        f"Overall: {'pass' if architecture.passed else 'needs attention'}",
        _bullets(_architecture_lines(architecture), empty=architecture.summary),
        "",
        "## Capabilities",
        f"Overall: {'pass' if capability.passed else 'needs attention'}",
        _bullets(_capability_lines(capability), empty=capability.summary),
        "",
        "## Registry",
        f"Validated registry files: {report.registry_count}",
        "",
        "Useful next commands:",
        "- `goals next --agent codex` or `goals next --agent claude`",
        "- `goals view`",
    ]
    return "\n".join(lines) + "\n"


def render_view_workflow(report: WorkflowView) -> str:
    return "\n".join(
        [
            "# Goal View",
            "",
            f"Goal: {report.snapshot.objective}",
            f"Dashboard: {_dashboard_link(report.dashboard_path)} (click to open)",
            f"Architecture map: `{report.architecture_path}`",
            f"Portable goal spec: `{report.portable_path}`",
            "",
            "Open the dashboard file in a browser for the user-friendly status page.",
            "The portable spec (`.goals/`) is meant to be committed so any agent can",
            "resume this goal. Raw check output is left out and some local folders are",
            "replaced; commands and notes are as written, so a typed secret is exported.",
        ]
    ) + "\n"


def _dashboard_link(path: Path) -> str:
    """Render the dashboard path as a bare, clickable file:// URL.

    Terminals linkify a bare URL but not a backtick-wrapped path, and `as_uri`
    encodes spaces correctly (worktree dirs can contain them). Matches the
    pattern already used for `goals view --open` (cli.py).
    """
    return path.resolve().as_uri()


def _agent_label(plan: ModeAPlan) -> str:
    status = "ready" if plan.adapter_ready else "not confirmed"
    detail = f" - {plan.adapter_detail}" if plan.adapter_detail else ""
    return f"{plan.adapter} ({status}{detail})"


def _paste_target(agent: str) -> str:
    if agent == "codex":
        return "Codex"
    if agent == "claude":
        return "Claude Code"
    return "your native agent"


def _bullets(items: list[str], *, empty: str) -> str:
    if not items:
        return f"- {empty}"
    return "\n".join(f"- {item}" for item in items)


def _confirmation_section(snapshot: GoalSnapshot) -> list[str]:
    lines = confirmation_lines(snapshot)
    if not lines:
        return []
    return ["", "## Your Replies On Record", _bullets(lines, empty="")]


def _issue_lines(report: GoalIssueReport) -> list[str]:
    lines = []
    for issue in report.issues[:8]:
        owner = "user" if issue.needs_user else "agent"
        action = f" Next: {issue.suggested_action}" if issue.suggested_action else ""
        summary = issue.summary.rstrip(".")
        category = f"[{issue.category}]" if issue.category else ""
        lines.append(f"[{issue.severity}][{owner}][{issue.area}]{category} {summary}.{action}")
    if len(report.issues) > 8:
        lines.append(f"{len(report.issues) - 8} more issue(s); run `goals issues`.")
    return lines


def _merge_lines(report: MergeReadinessReport) -> list[str]:
    lines = []
    for finding in report.findings[:6]:
        owner = "user" if finding.needs_user else "agent"
        action = f" Next: {finding.suggested_action}" if finding.suggested_action else ""
        summary = finding.summary.rstrip(".")
        lines.append(f"[{finding.severity}][{owner}][{finding.area}] {summary}.{action}")
    if len(report.findings) > 6:
        lines.append(f"{len(report.findings) - 6} more finding(s); run `goals merge-check`.")
    return lines


def render_finish_workflow(report: WorkflowFinish) -> str:
    lines = [
        "# Goal Finish",
        "",
        f"Goal: {report.snapshot.objective}",
        f"Status: {report.snapshot.status}",
        f"Overall: {'pass' if report.passed else 'needs attention'}",
        f"Portable spec: `{report.export.markdown_path}`",
        "",
        "## Closeout Gate",
    ]
    if report.snapshot.status != GoalStatus.COMPLETE:
        lines.append("- Goal is not complete; every phase must be reviewed and accepted first.")
    unaccepted = [
        phase.phase_id for phase in report.snapshot.phases if phase.status != PhaseStatus.ACCEPTED
    ]
    if unaccepted:
        lines.append(f"- Unaccepted phases: {', '.join(unaccepted)}")
    if not report.check.passed:
        lines.append("- `goals check` still reports issues, merge risk, or architecture risk.")
    if report.passed:
        lines.append("- All phases are accepted and the final check passed.")
    lines.extend(
        [
            "",
            "## Check Summary",
            f"- Issues: {report.check.issues.summary}",
            f"- Merge: {report.check.merge.summary}",
            f"- Architecture: {report.check.architecture.summary}",
            f"- {render_proof_line(report.snapshot)}",
            *(f"- {note}" for note in report.replaced_preconditions),
            # A finished goal still says which of the user's answers weren't on record.
            *_confirmation_section(report.snapshot),
            *_rerun_section(report.check),
        ]
    )
    if report.memory_digest:
        lines.extend(["", "## Goal Execution Memory", report.memory_digest.rstrip()])
    lines.extend(
        [
            "",
            "Next:",
            "- Commit the refreshed `.goals` portable state with the implementation.",
        ]
    )
    return "\n".join(lines) + "\n"


def _architecture_lines(report: ArchitectureCheckReport) -> list[str]:
    lines = []
    for finding in report.findings[:6]:
        action = f" Next: {finding.suggested_action}" if finding.suggested_action else ""
        summary = finding.summary.rstrip(".")
        lines.append(f"[{finding.severity}][{finding.area}] {summary}.{action}")
    if len(report.findings) > 6:
        lines.append(
            f"{len(report.findings) - 6} more finding(s); run `goals architecture check`."
        )
    return lines


def _capability_lines(report: CapabilityCheckReport) -> list[str]:
    lines = []
    for gap in report.gaps[:6]:
        owner = "user" if gap.needs_user else "agent"
        action = f" Next: {gap.suggested_action}" if gap.suggested_action else ""
        summary = gap.title.rstrip(".")
        lines.append(f"[{gap.severity}][{owner}][{gap.status}] {summary}.{action}")
    if len(report.gaps) > 6:
        lines.append(f"{len(report.gaps) - 6} more gap(s); run `goals capability check`.")
    return lines
