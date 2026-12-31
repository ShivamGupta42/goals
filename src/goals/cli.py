from __future__ import annotations

import json
import os
import sys
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Optional, cast

import typer
from pydantic import ValidationError

from goals import run_command
from goals.adapters import adapter_check
from goals.agent_hooks import record_user_prompt, session_start_payload, stop_payload
from goals.architecture import (
    analyze_code_architecture,
    architecture_for_snapshot,
    build_architecture_brief,
    render_architecture_check_report,
    render_architecture_brief,
)
from goals.audit import (
    build_audit_report,
    build_event_lineage,
    build_phase_lineage,
    render_audit_report,
    render_lineage,
)
from goals.brief import build_goal_brief, render_goal_brief
from goals.capabilities import analyze_capabilities, render_capability_report
from goals.checkpoints import checkpoint_is_asked, render_current_checkpoint_brief
from goals.checkpoint_workflows import (
    current_checkpoint,
    checkpoint_provenance,
    not_rechecked_note,
    record_checkpoint as record_checkpoint_workflow,
    _shown,
    unverified_closes,
    render_checkpoint_list,
    waive_checkpoint as waive_checkpoint_workflow,
)
from goals.decisions import render_decision_brief
from goals.empty_checks import empty_check_warnings, empty_checks, is_empty_check
from goals.gates import NOT_RECHECKED_CHECKPOINT
from goals.decision_workflows import (
    decision_brief_workflow,
    explain_decision_workflow,
    record_decision as record_decision_workflow,
)
from goals.issues import analyze_goal_issues, render_issue_report
from goals.memory import (
    absorb_goal_memory,
    append_memory_entry,
    apply_memory_sync,
    derive_memory_suggestions,
    latest_event_ref,
    load_memory,
    memory_path,
    plan_memory_sync,
    render_memory_sync_plan,
    render_memory_suggestions,
)
from goals.loop_builder import (
    load_design,
    new_session,
    profile_root_for_loop_path,
    render_loop_html,
    run_builder,
    run_script,
    save_design,
)
from goals.loop_check import (
    AgentName,
    apply_fixes,
    check_loop,
    render_fix_summary,
    render_loop_check_report,
)
from goals.loop_catalog import import_loop_design, render_import_result
from goals.diagram import render_architecture as render_architecture_diagram
from goals.diagram import render_loop as render_loop_diagram
from goals.loop_improve import (
    apply_loop_improvements,
    log_phase_regression,
    plan_loop_improvements,
    render_loop_improvement_plan,
    render_regression_report,
)
from goals.merge_readiness import analyze_merge_readiness, render_merge_readiness_report
from goals.metrics import build_metrics_report, render_metrics_report
from goals.mode_a import ModeAAdapter, build_mode_a_plan
from goals.handoff import record_session_note
from goals.journey import render_journey_text
from goals.models import (
    Assumption,
    CheckpointKind,
    CheckpointStatus,
    Decision,
    DesiredProperty,
    DiscoveryRevision,
    Event,
    EventType,
    Evidence,
    GateVerdict,
    GoalArchitectureMap,
    GoalBudget,
    GoalSnapshot,
    PainPoint,
    Phase,
    PermissionPolicyReport,
    PhaseCheckpoint,
    PhaseStatus,
    Precondition,
    ProblemBreakdown,
    SelfEvolutionEntry,
    SourceClaim,
    SourceRecord,
    Subproblem,
    Verification,
)
from goals.permission_policy import decide_permission, render_permission_report
from goals.phase_workflows import (
    accept_phase,
    record_phase_evidence,
    review_phase_workflow,
    start_phase,
    verify_phase_workflow,
)
from goals.registry import validate_registries
from goals.rubric import category_for
from goals.setup import render_setup_report, setup_agents
from goals.simulate import render_simulation_report, run_simulations
from goals.runtime import (
    active_goal_dir,
    append_event,
    build_relabel_check,
    claim_worktree,
    create_goal,
    emit_architecture,
    emit_dashboard,
    load_active_snapshot,
    replaced_precondition_notes,
    resolve_workspace,
)
from goals.skill_capabilities import render_skill_capability_report
from goals.skill_workflows import (
    import_skill,
    install_skills as install_skills_workflow,
    list_skills as list_skills_workflow,
    preflight_skills,
)
from goals.sources import render_claim_summary, render_source_freshness_report, render_source_summary
from goals.source_workflows import (
    record_source,
    source_freshness as source_freshness_workflow,
    source_list as source_list_workflow,
)
from goals.portability import (
    CONTEXT_TARGETS,
    emit_native_goal,
    export_goal,
    render_context_block,
    render_context_sync,
    render_export,
    render_native_goal_emission,
    sync_context_files,
)
from goals.skill_discovery import render_install_report, render_skills_list
from goals.storage import EventStore, GoalsError, atomic_write_text
from goals.tools import render_tool_health_report
from goals.tool_workflows import tool_doctor
from goals.user_memory import (
    INTERVIEW_QUESTIONS,
    add_preference,
    build_goal_memory_digest,
    build_personalization_context,
    forget_preference,
    load_user_memory,
    observations_path,
    preferences_from_insights,
    preferences_path,
    record_interview_answers,
    render_user_memory,
    unreadable_observation_lines,
)
from goals.workflows import (
    check_workflow,
    finish_workflow,
    next_workflow,
    render_check_workflow,
    render_finish_workflow,
    render_start_workflow,
    render_view_workflow,
    start_workflow,
    view_workflow,
)

app = typer.Typer(help="Goals helps AI agents finish bigger tasks without losing track.")
adapter_app = typer.Typer(help="Native goal loop adapters.")
architecture_app = typer.Typer(help="Render and record goal architecture maps.")
assess_app = typer.Typer(help="Record the building journey — assumptions and problem breakdowns.")
capability_app = typer.Typer(help="Check skill and tool capabilities before work proceeds.")
context_app = typer.Typer(help="Sync the goal into portable AGENTS.md / CLAUDE.md.")
checkpoint_app = typer.Typer(help="Record and inspect phase checkpoints.")
decision_app = typer.Typer(help="Explain decisions with goal history.")
hooks_app = typer.Typer(help="Emit Claude Code plugin hook payloads.")
loop_app = typer.Typer(help="Visually build, check, and improve goal loops.")
memory_app = typer.Typer(help="Record and inspect self-evolution memory.")
permission_app = typer.Typer(help="Explain whether a tool or action should ask the user.")
phase_app = typer.Typer(help="Agent phase protocol.")
skills_app = typer.Typer(help="Discover and install skills from agent dirs.")
source_app = typer.Typer(help="Record and inspect source evidence.")
tools_app = typer.Typer(help="Inspect local tool capability health.")
user_app = typer.Typer(help="Record and inspect private global user memory.")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"goals {package_version('goals')}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_print_version,
        is_eager=True,
        help="Show the installed version and exit.",
    ),
) -> None:
    # No docstring: it would replace the app's own help text.
    pass


def _load_json_model(inline: str | None, file: Optional[Path], model):
    """Read inline-or-``--file`` JSON into a model with clean errors.

    CLI args are a user-input boundary: an unreadable ``--file``, malformed JSON,
    or a payload that fails validation must all surface as a plain ``Error: …``,
    not a raw traceback. ``_handle`` only catches ``GoalsError``, so we translate
    ``OSError`` (read), ``JSONDecodeError`` (parse), and pydantic
    ``ValidationError`` (schema) here. The caller still enforces exactly-one-of
    inline/``--file`` so it can word that message naturally.
    """
    if file is not None:
        try:
            raw: str | None = file.read_text(encoding="utf-8")
        except OSError as exc:
            raise GoalsError(f"Could not read {file}: {exc}") from exc
    else:
        raw = inline
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise GoalsError(f"Invalid JSON: {exc}") from exc
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise GoalsError(_format_validation_error(model, exc)) from exc


def _format_validation_error(model, exc: ValidationError) -> str:
    """Turn a raw pydantic error into an actionable, agent-friendly message.

    The common authoring mistake is an extra key the model forbids (e.g. a
    ``summary`` field on ``Evidence``, or a stray key inside a nested
    ``verifications[i]``). Name the offending keys by their full path and list
    what is allowed, instead of leaving the agent to decode a pydantic
    traceback. Non-"extra" problems (missing/type errors) are summarised too —
    never silently dropped — so a mixed payload surfaces all of its issues.
    """
    extra_paths: list[str] = []
    other: list[str] = []
    for err in exc.errors():
        loc = err.get("loc") or ()
        path = ".".join(str(part) for part in loc) or "(root)"
        if err.get("type") == "extra_forbidden":
            extra_paths.append(path)
        else:
            other.append(f"{path}: {err.get('msg', 'invalid')}")
    if not extra_paths and not other:
        return f"Invalid {model.__name__}: {exc}"
    allowed = ", ".join(sorted(model.model_fields)) or "(none)"
    parts: list[str] = []
    if extra_paths:
        parts.append("unknown field(s): " + ", ".join(sorted(set(extra_paths))))
    if other:
        parts.append("other problem(s): " + "; ".join(other))
    return (
        f"Invalid {model.__name__}: "
        + ". ".join(parts)
        + f". Allowed top-level fields: {allowed}."
    )


def _parse_subproblem(spec: str) -> Subproblem:
    """Parse a flag-mode sub-problem: "statement | task1; task2 | q1; q2".

    Only the statement is required; the tasks and open-questions segments are
    optional and each splits on ``;``. Lets a user author a breakdown without
    writing nested JSON.
    """
    parts = [segment.strip() for segment in spec.split("|")]
    statement = parts[0]
    if not statement:
        raise GoalsError("A --subproblem needs a statement before the first '|'.")
    tasks = [t.strip() for t in parts[1].split(";") if t.strip()] if len(parts) > 1 else []
    questions = [q.strip() for q in parts[2].split(";") if q.strip()] if len(parts) > 2 else []
    return Subproblem(statement=statement, tasks=tasks, open_questions=questions)


def _not_rechecked_note(snapshot: GoalSnapshot) -> str:
    events = EventStore(active_goal_dir(Path.cwd())).read_events()
    return not_rechecked_note(events, snapshot)


def _handle(fn):
    try:
        return fn()
    except GoalsError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED)
        raise typer.Exit(1) from exc


@app.command(rich_help_panel="Simple workflow")
def start(
    objective: Optional[str] = typer.Argument(None),
    agent: ModeAAdapter = typer.Option(
        "auto",
        "--agent",
        "--adapter",
        help="Native agent to prepare instructions for.",
    ),
    autonomy: str = typer.Option("standard", help="careful, standard, fast, or swarm"),
    why: str = typer.Option("", help="Plain-language reason this goal matters."),
    new: Optional[Path] = typer.Option(None, help="Create a new minimal project first."),
    worktree: bool = typer.Option(
        False, "--worktree", help="Force an isolated worktree (best for several goals at once)."
    ),
    in_place: bool = typer.Option(
        False, "--in-place", help="Work on the current branch (ignored on main/master)."
    ),
    loop: Optional[Path] = typer.Option(
        None, "--loop", help="Start from a saved loop-design.json or .goals directory."
    ),
) -> None:
    """Start a goal and show the shortest next steps."""

    def run():
        if objective is None and loop is None:
            raise GoalsError("Provide an objective or --loop.")
        if worktree and in_place:
            raise GoalsError("Choose either --worktree or --in-place, not both.")
        requested = "worktree" if worktree else "in_place" if in_place else "auto"
        # On a feature branch with no explicit choice, offer the worktree-vs-in-place
        # decision interactively; non-interactive callers (agents) get the safe default.
        if requested == "auto" and new is None and sys.stdin.isatty():
            plan = resolve_workspace(Path.cwd(), requested="auto")
            if plan.ambiguous:
                answer = typer.prompt(
                    f"On branch '{plan.base_branch}'. Work in place (simplest, no cd), "
                    "or isolate this goal in a worktree (for several goals at once)? "
                    "[in-place/worktree]",
                    default="in-place",
                )
                requested = "worktree" if answer.strip().lower().startswith("w") else "in_place"
        report = start_workflow(
            objective or "",
            Path.cwd(),
            agent=agent,
            autonomy=autonomy,
            why=why,
            new_project=new,
            workspace=requested,
            loop=loop,
        )
        typer.echo(render_start_workflow(report))

    _handle(run)


@app.command("next", rich_help_panel="Simple workflow")
def next_command(
    agent: ModeAAdapter = typer.Option(
        "auto",
        "--agent",
        "--adapter",
        help="Native agent to prepare instructions for.",
    ),
    full: bool = typer.Option(
        False, "--full", help="Print the complete protocol (gates, permissions, sources, memory)."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print machine-readable JSON (evidence template, allowed fields, skills)."
    ),
) -> None:
    """Refresh goal files and print the next paste-ready agent handoff.

    Prints a short, act-now handoff by default; add ``--full`` for the complete
    protocol with every gate, permission, source, and memory step. Use ``--json``
    to get the exact evidence schema (field names + which keys are allowed)
    before authoring an evidence file, and the skills to load for the current phase.
    """

    def run():
        if json_output:
            # --json is a machine API: a complete goal (no current phase) must
            # return a structured payload, not a plain-text GoalsError.
            try:
                report = next_workflow(Path.cwd(), agent=agent, full=full)
            except GoalsError as exc:
                typer.echo(json.dumps({"current_phase": None, "error": str(exc)}, indent=2))
                return
            payload = {
                "current_phase": report.plan.current_phase,
                "evidence_file": report.plan.evidence_file,
                "skills": [s.model_dump(mode="json") for s in report.plan.skills],
                "evidence_template": report.plan.evidence_template.model_dump(mode="json"),
                "evidence_fields": sorted(Evidence.model_fields),
                "verification_fields": sorted(Verification.model_fields),
                "note": (
                    "Author evidence to these fields only (extra keys are rejected). "
                    "'ran'/'passed' on verifications are engine-owned and set by "
                    "`goals phase verify`."
                ),
            }
            typer.echo(json.dumps(payload, indent=2))
            return
        report = next_workflow(Path.cwd(), agent=agent, full=full)
        typer.echo(report.plan.prompt)

    _handle(run)


@app.command("note", rich_help_panel="Simple workflow")
def note_command(
    stopped: str = typer.Option(..., "--stopped", help="Where this session stopped."),
    next_step: str = typer.Option(..., "--next", help="The next step for whoever picks this up."),
    tried: Optional[list[str]] = typer.Option(
        None, "--tried", help="Something tried and how it went (up to 3)."
    ),
    question: Optional[list[str]] = typer.Option(
        None, "--question", help="A question still open (up to 3)."
    ),
) -> None:
    """Leave a handoff note so a fresh session starts where this one stopped.

    Each field is at most 200 characters; longer input is refused, never cut. Only the
    latest note is shown (in HANDOFF.md, the session start, and `goals next`).
    """

    def run():
        note = record_session_note(
            Path.cwd(),
            stopped=stopped,
            next_step=next_step,
            tried=list(tried or []),
            questions=list(question or []),
        )
        where = f" ({note.phase_id})" if note.phase_id else ""
        typer.echo(
            f"Note saved{where}. A fresh session sees it at session start, in HANDOFF.md, "
            "and in `goals next`."
        )

    _handle(run)


@app.command(rich_help_panel="Simple workflow")
def check(
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when the combined check needs attention.",
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Refresh the portable `.goals` export while checking.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
    rerun: bool = typer.Option(
        False,
        "--rerun",
        help="Run every accepted phase's recorded checks again. A check that fails now "
        "makes its phase's proof stale.",
    ),
) -> None:
    """Run the main goal health checks in one command; read-only unless --rerun is given."""

    def run():
        report = check_workflow(Path.cwd(), refresh=refresh, rerun=rerun)
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "goal_id": report.snapshot.goal_id,
                        "passed": report.passed,
                        "brief": report.brief.model_dump(mode="json"),
                        "issues": report.issues.model_dump(mode="json"),
                        **(
                            {
                                "rerun": {
                                    "results": [
                                        r.model_dump(mode="json") for r in report.rerun.results
                                    ],
                                    "not_rechecked": [
                                        c._asdict() for c in report.rerun.not_rechecked
                                    ],
                                    "state_checks": [
                                        c._asdict() for c in report.rerun.state_checks
                                    ],
                                    "open": [f.message for f in report.rerun_open],
                                }
                            }
                            if report.rerun is not None
                            else {}
                        ),
                        "checkpoint": (
                            report.checkpoint.model_dump(mode="json")
                            if report.checkpoint
                            else None
                        ),
                    },
                    indent=2,
                )
            )
        else:
            typer.echo(render_check_workflow(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@app.command(rich_help_panel="Simple workflow")
def finish(
    strict: bool = typer.Option(True, "--strict/--no-strict", help="Exit non-zero if closeout is not ready."),
) -> None:
    """Run closeout checks and refresh portable state without bypassing phase gates."""

    def run():
        report = finish_workflow(Path.cwd())
        typer.echo(render_finish_workflow(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@app.command(rich_help_panel="Simple workflow")
def view(
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the dashboard in the default browser.",
    ),
) -> None:
    """Refresh and show the dashboard and architecture file paths."""

    def run():
        report = view_workflow(Path.cwd())
        if open_browser:
            import webbrowser

            webbrowser.open(report.dashboard_path.resolve().as_uri())
        typer.echo(render_view_workflow(report))

    _handle(run)


@app.command(rich_help_panel="Portability")
def export() -> None:
    """Write the portable, committable goal spec to `.goals/`."""

    def run():
        typer.echo(render_export(export_goal(Path.cwd())))

    _handle(run)


@app.command(rich_help_panel="Portability")
def emit(
    agent: str = typer.Option(
        "claude",
        "--agent",
        "--adapter",
        help="Native agent to emit a stop-condition for: claude or codex.",
    ),
) -> None:
    """Emit a native `/goal` stop-condition from the current phase's acceptance."""

    def run():
        if agent not in ("claude", "codex"):
            raise GoalsError("--agent must be 'claude' or 'codex'.")
        typer.echo(render_native_goal_emission(emit_native_goal(Path.cwd(), agent)))

    _handle(run)


@context_app.command("sync")
def context_sync(
    target: str = typer.Option(
        "both",
        help="Which files to sync: agents, claude, or both.",
    ),
) -> None:
    """Sync the active goal into AGENTS.md and/or CLAUDE.md managed blocks."""

    def run():
        mapping = {
            "agents": ("AGENTS.md",),
            "claude": ("CLAUDE.md",),
            "both": CONTEXT_TARGETS,
        }
        if target not in mapping:
            raise GoalsError("--target must be 'agents', 'claude', or 'both'.")
        typer.echo(render_context_sync(sync_context_files(Path.cwd(), targets=mapping[target])))

    _handle(run)


app.add_typer(adapter_app, name="adapter", rich_help_panel="Advanced building blocks")
app.add_typer(architecture_app, name="architecture", rich_help_panel="Advanced building blocks")
app.add_typer(assess_app, name="assess", rich_help_panel="Advanced building blocks")
app.add_typer(capability_app, name="capability", rich_help_panel="Advanced building blocks")
app.add_typer(checkpoint_app, name="checkpoint", rich_help_panel="Advanced building blocks")
app.add_typer(context_app, name="context", rich_help_panel="Portability")
app.add_typer(decision_app, name="decision", rich_help_panel="Advanced building blocks")
app.add_typer(hooks_app, name="hooks", rich_help_panel="Portability")
app.add_typer(loop_app, name="loop", rich_help_panel="Simple workflow")
app.add_typer(memory_app, name="memory", rich_help_panel="Advanced building blocks")
app.add_typer(permission_app, name="permission", rich_help_panel="Advanced building blocks")
app.add_typer(phase_app, name="phase", rich_help_panel="Advanced building blocks")
app.add_typer(skills_app, name="skills", rich_help_panel="Portability")
app.add_typer(source_app, name="source", rich_help_panel="Advanced building blocks")
app.add_typer(tools_app, name="tools", rich_help_panel="Advanced building blocks")
app.add_typer(user_app, name="user", rich_help_panel="Advanced building blocks")


@app.command(rich_help_panel="Advanced building blocks")
def create(
    objective: str,
    autonomy: str = typer.Option("standard", help="careful, standard, fast, or swarm"),
    why: str = typer.Option("", help="Plain-language reason this goal matters."),
    adapter: ModeAAdapter = typer.Option(
        "auto", help="Native agent adapter to generate instructions for."
    ),
    new: Optional[Path] = typer.Option(None, help="Create a new minimal project first."),
) -> None:
    """Create a goal worktree and initial file-backed state."""

    def run():
        snapshot = create_goal(
            objective,
            Path.cwd(),
            autonomy=autonomy,
            why=why,
            new_project=new,
            budget_required=True,
        )
        emit_dashboard(Path(snapshot.topology.worktree_path))
        plan = build_mode_a_plan(snapshot, adapter)
        typer.echo(f"Created goal: {snapshot.goal_id}")
        typer.echo(f"Worktree: {snapshot.topology.worktree_path}")
        typer.echo(
            f"Adapter: {plan.adapter} ({'ready' if plan.adapter_ready else 'not confirmed'})"
        )
        typer.echo(plan.prompt)

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def status(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show the active goal status."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "goal_id": snapshot.goal_id,
                        "objective": snapshot.objective,
                        "status": str(snapshot.status),
                        "current_phase": snapshot.current_phase,
                        "event_count": snapshot.event_count,
                    },
                    indent=2,
                )
            )
            return
        typer.echo(f"Goal: {snapshot.objective}")
        typer.echo(f"Status: {snapshot.status}")
        typer.echo(f"Current phase: {snapshot.current_phase or 'none'}")
        typer.echo(f"Events: {snapshot.event_count}")

    _handle(run)


@context_app.command("show")
def context_show(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Print the active goal's context block (for agent session hooks)."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        if not json_output:
            typer.echo(render_context_block(snapshot))
            return
        brief = build_goal_brief(snapshot)
        current = next(
            (p for p in snapshot.phases if p.phase_id == snapshot.current_phase), None
        )
        typer.echo(
            json.dumps(
                {
                    "goal_id": snapshot.goal_id,
                    "objective": snapshot.objective,
                    "status": str(snapshot.status),
                    "current_phase": snapshot.current_phase,
                    "phase_title": current.title if current else None,
                    "acceptance_criteria": list(current.acceptance_criteria) if current else [],
                    "waiting_on": brief.waiting_on,
                    "worktree_path": snapshot.topology.worktree_path,
                    "next_step": brief.current_step,
                },
                indent=2,
            )
        )

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def issues(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
    strict: bool = typer.Option(
        False, "--strict", help="Exit non-zero when blocking issues exist."
    ),
) -> None:
    """Report issues that could stop the active goal from succeeding."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        report = analyze_goal_issues(snapshot)
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_issue_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@capability_app.command("check")
def capability_check(
    agent: str = typer.Option(
        "auto",
        "--agent",
        "--adapter",
        help="Agent inventory to check against: auto, claude, or codex.",
    ),
    need: Optional[list[str]] = typer.Option(
        None,
        "--need",
        help="Explicit capability need, e.g. skill:browser or browser:visual checks.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when a required capability is missing.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Check whether this goal has the skills/tools it appears to need."""

    def run():
        adapter = _validate_choice(agent, {"auto", "claude", "codex"}, "agent")
        snapshot = load_active_snapshot(Path.cwd())
        try:
            report = analyze_capabilities(
                snapshot,
                adapter=adapter,  # type: ignore[arg-type]
                explicit_needs=need or [],
            )
        except ValueError as exc:
            raise GoalsError(str(exc)) from exc
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_capability_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def brief(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show a plain-language brief for the active goal."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        goal_brief = build_goal_brief(snapshot)
        if json_output:
            typer.echo(goal_brief.model_dump_json(indent=2))
        else:
            typer.echo(
                render_goal_brief(
                    goal_brief,
                    replaced_precondition_notes(Path.cwd()),
                    _not_rechecked_note(snapshot),
                )
            )

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def metrics(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show how this repo's past goals went, counted from their event logs (read-only)."""

    def run():
        report = build_metrics_report(Path.cwd())
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_metrics_report(report))

    _handle(run)


@app.command("merge-check", rich_help_panel="Advanced building blocks")
def merge_check(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
    strict: bool = typer.Option(
        False, "--strict", help="Exit non-zero when blocking merge findings exist."
    ),
) -> None:
    """Report migration, branch, and parallel-worktree risks before merge."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        report = analyze_merge_readiness(snapshot)
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_merge_readiness_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def dashboard() -> None:
    """Regenerate the active goal dashboard."""

    def run():
        typer.echo(str(emit_dashboard(Path.cwd())))

    _handle(run)


@checkpoint_app.command("current")
def checkpoint_current(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show the current checkpoint in plain language."""

    def run():
        brief = current_checkpoint(Path.cwd())
        if json_output:
            typer.echo(brief.model_dump_json(indent=2))
        else:
            typer.echo(render_current_checkpoint_brief(brief))
            if brief.checkpoint_id == NOT_RECHECKED_CHECKPOINT:
                note = _not_rechecked_note(load_active_snapshot(Path.cwd()))
                if note:
                    typer.echo(f"\n{note}")

    _handle(run)


@checkpoint_app.command("list")
def checkpoint_list() -> None:
    """List recorded phase checkpoints."""

    def run():
        typer.echo(render_checkpoint_list(load_active_snapshot(Path.cwd())))

    _handle(run)


@checkpoint_app.command("record")
def checkpoint_record(
    phase_id: str,
    checkpoint_id: str,
    title: str = typer.Option("", "--title", help="Plain-language checkpoint title."),
    kind: Optional[CheckpointKind] = typer.Option(
        None, "--kind", help="Checkpoint kind (default: keep the recorded kind, else custom)."
    ),
    status: Optional[CheckpointStatus] = typer.Option(
        None,
        "--status",
        help="pending, passed, blocked, needs_user, or waived "
        "(default: keep the recorded status, else passed).",
    ),
    required: Optional[bool] = typer.Option(
        None,
        "--required/--optional",
        help="Whether this checkpoint blocks acceptance (default: keep, else required).",
    ),
    needs_user: Optional[bool] = typer.Option(
        None,
        "--needs-user/--agent-can-complete",
        help="Whether this checkpoint needs a user answer (default: keep, else no).",
    ),
    summary: str = typer.Option("", "--summary", help="Plain-language checkpoint summary."),
    evidence_refs: Optional[list[str]] = typer.Option(
        None, "--evidence-ref", help="Evidence reference. Repeat for multiple refs."
    ),
    decision_refs: Optional[list[str]] = typer.Option(
        None, "--decision-ref", help="Decision reference. Repeat for multiple refs."
    ),
    notes: str = typer.Option("", "--notes", help="What changed or why this checkpoint exists."),
    user_message: Optional[str] = typer.Option(
        None, "--user-message", help="Cite this recorded user reply (default: the latest one)."
    ),
    unverified: bool = typer.Option(
        False,
        "--unverified",
        help="Close a user checkpoint with no recorded reply (hosts without the Goals hook). "
        "Shown as not verified; refused to a session Goals has recorded a reply from.",
    ),
) -> None:
    """Record or update a phase checkpoint.

    Passing or waiving a user checkpoint (kind understanding, human_validation,
    or approval, or one ever put to the user) needs the user's reply, recorded
    by Goals after it was asked — or --unverified, which is shown as such.
    The two approvals that lift a rule (not-rechecked, change-kind) count in full
    only on a reply the Goals hook recorded. --unverified takes them from a yes
    typed at a terminal, on a goal no agent session has touched, and records
    them as not verified: an accident guard, not proof of a person. Options you
    leave out keep their recorded values.
    """

    def run():
        checkpoint = record_checkpoint_workflow(
            Path.cwd(),
            phase_id,
            checkpoint_id,
            kind=kind,
            title=title,
            status=status,
            required=required,
            needs_user=needs_user,
            summary=summary,
            evidence_refs=evidence_refs,
            decision_refs=decision_refs,
            notes=notes,
            user_message_id=user_message,
            unverified=unverified,
            confirm_person=_person_confirms,
        )
        typer.echo(f"Recorded checkpoint {checkpoint_id} for {phase_id} ({checkpoint.status})")
        _echo_provenance(checkpoint)

    _handle(run)


def _stdin_is_terminal() -> bool:
    return sys.stdin.isatty()


def _person_confirms(question: str) -> bool:
    """A yes typed at an interactive terminal: the only sign of a person Goals can take itself."""
    return _stdin_is_terminal() and typer.confirm(question, default=False)


def _echo_provenance(checkpoint) -> None:
    """Say which reply closed a user checkpoint, so a wrong citation is caught now."""
    if not (checkpoint.user_message_id or checkpoint.unverified):
        return
    snapshot = load_active_snapshot(Path.cwd())
    line = checkpoint_provenance(snapshot, checkpoint)
    if line and checkpoint.user_message_id:
        typer.echo(f"{line} ({checkpoint.user_message_id})")
    elif line:
        typer.echo(line)


@checkpoint_app.command("waive")
def checkpoint_waive(
    phase_id: str,
    checkpoint_id: str,
    reason: str = typer.Option(..., "--reason", help="Why it is safe to waive this checkpoint."),
    user_message: Optional[str] = typer.Option(
        None, "--user-message", help="Cite this recorded user reply (default: the latest one)."
    ),
    unverified: bool = typer.Option(
        False, "--unverified", help="Waive a user checkpoint with no recorded reply (not verified)."
    ),
) -> None:
    """Waive an existing required checkpoint with a reason."""

    def run():
        checkpoint = waive_checkpoint_workflow(
            Path.cwd(),
            phase_id,
            checkpoint_id,
            reason,
            user_message_id=user_message,
            unverified=unverified,
        )
        typer.echo(f"Waived checkpoint {checkpoint_id} for {phase_id}")
        _echo_provenance(checkpoint)

    _handle(run)


_DEFAULT = run_command.DEFAULT_LIMITS
_UNATTENDED_PANEL = "Unattended run (--unattended)"


@app.command(
    rich_help_panel="Advanced building blocks",
    help="Print the next native-agent instruction, or with --unattended drive the goal with "
    "Claude Code sessions until it is done, needs you, or reaches a limit.\n\n"
    "--unattended spends real money, so --max-usd is required. It is not a sandbox: for any "
    "project whose files you would not give to someone you do not know, run it in a "
    "disposable copy. A new goal's first "
    "phase needs your yes, so a first run stops there (exit 2) and leaves waiting.md beside "
    "its ledger, saying what is asked: answer with --reply, or in an attended session, then "
    "--resume.\n\n"
    "Exit codes: 0 the goal is done; 1 refused before any session started; 2 the goal "
    "waits for you; 3 a limit was reached; 4 the run is stuck; 5 the agent or the tool failed; "
    "130 you stopped it. A command line Typer cannot parse also exits 2.",
)
def run(
    adapter: ModeAAdapter = typer.Option(
        "auto", help="Native agent adapter to generate instructions for."
    ),
    objective: Optional[str] = typer.Argument(
        None, help="With --unattended: create this goal first, then run it."
    ),
    unattended: bool = typer.Option(
        False, "--unattended", rich_help_panel=_UNATTENDED_PANEL,
        help="Start Claude Code sessions on the goal, one after another, with nobody watching.",
    ),
    resume: bool = typer.Option(
        False, "--resume", rich_help_panel=_UNATTENDED_PANEL,
        help="With --unattended: go on with a run (--run-id, or the goal's only run).",
    ),
    stop: bool = typer.Option(
        False, "--stop", rich_help_panel=_UNATTENDED_PANEL,
        help="Ask the goal's run to stop (from a second terminal).",
    ),
    status: bool = typer.Option(
        False, "--status", rich_help_panel=_UNATTENDED_PANEL,
        help="Show the goal's runs, its lock and its stop file. Changes nothing.",
    ),
    reply: Optional[str] = typer.Option(
        None, "--reply", rich_help_panel=_UNATTENDED_PANEL,
        help="Answer what a run waits on with these words, then go on with it, as --resume "
        "does (it spends money). Its waiting.md says when this works; otherwise answer in an "
        "attended session, then --resume.",
    ),
    notify_cmd: Optional[str] = typer.Option(
        None, "--notify-cmd", rich_help_panel=_UNATTENDED_PANEL,
        help="A shell command to run when the run ends, whatever its exit code (not when this "
        "command line itself is refused), with "
        "GOALS_RUN_MESSAGE, GOALS_RUN_EXIT and GOALS_RUN_FILE (its waiting.md) in its "
        "environment. It gets only PATH, HOME and a few such variables, no secrets. Never "
        "saved: give it again with --resume or --reply.",
    ),
    max_usd: Optional[float] = typer.Option(
        None, "--max-usd", rich_help_panel=_UNATTENDED_PANEL,
        help="Required: the most the run may spend, in US dollars.",
    ),
    max_tokens: Optional[int] = typer.Option(
        None, "--max-tokens", rich_help_panel=_UNATTENDED_PANEL,
        help="An extra cap on tokens, checked while a session runs (needs --max-usd too).",
    ),
    max_hours: Optional[float] = typer.Option(
        None, "--max-hours", rich_help_panel=_UNATTENDED_PANEL,
        help=f"Total work time. Default {_DEFAULT['max_hours']:g}.",
    ),
    step_minutes: Optional[float] = typer.Option(
        None, "--step-minutes", rich_help_panel=_UNATTENDED_PANEL,
        help=f"One session's clock. Default {_DEFAULT['step_minutes']:g}.",
    ),
    max_steps: Optional[int] = typer.Option(
        None, "--max-steps", rich_help_panel=_UNATTENDED_PANEL,
        help=f"Sessions in the run. Default {_DEFAULT['max_steps']:g}.",
    ),
    max_failed_reviews: Optional[int] = typer.Option(
        None, "--max-failed-reviews", rich_help_panel=_UNATTENDED_PANEL,
        help=f"Give up after this many failed reviews on one phase. "
        f"Default {_DEFAULT['max_failed_reviews']:g}.",
    ),
    max_stalled_steps: Optional[int] = typer.Option(
        None, "--max-stalled-steps", rich_help_panel=_UNATTENDED_PANEL,
        help=f"Give up when this many consecutive steps get no phase accepted (a step that "
        f"records nothing counts twice). Default {_DEFAULT['max_stalled_steps']:g}.",
    ),
    step_share: Optional[float] = typer.Option(
        None, "--step-share", rich_help_panel=_UNATTENDED_PANEL,
        help=f"The most one session may spend, as a share of the money cap (and of a token "
        f"cap). Default {_DEFAULT['step_share']:g}.",
    ),
    model: Optional[str] = typer.Option(
        None, "--model", rich_help_panel=_UNATTENDED_PANEL,
        help="The model for every session. Default: none given, Claude Code picks.",
    ),
    allow: Optional[list[str]] = typer.Option(
        None, "--allow", rich_help_panel=_UNATTENDED_PANEL,
        help='Another tool rule sessions may use without asking, such as "Bash(npm test:*)". '
        "Repeatable.",
    ),
    pass_env: Optional[list[str]] = typer.Option(
        None, "--pass-env", rich_help_panel=_UNATTENDED_PANEL,
        help="Pass this environment variable to sessions too. Repeatable.",
    ),
    goal: Optional[str] = typer.Option(
        None, "--goal", rich_help_panel=_UNATTENDED_PANEL,
        help="The goal to act on, by id, when the folder has several.",
    ),
    run_id: Optional[str] = typer.Option(
        None, "--run-id", rich_help_panel=_UNATTENDED_PANEL,
        help="The run's id. Default for a new run: the time and a random part.",
    ),
    claude_bin: str = typer.Option("claude", "--claude-bin", hidden=True),
) -> None:
    """See the help text above; the unattended run is `goals.run_command`."""
    limits = run_command.Limits(
        max_usd=max_usd, max_tokens=max_tokens, max_hours=max_hours, step_minutes=step_minutes,
        max_steps=max_steps, max_failed_reviews=max_failed_reviews,
        max_stalled_steps=max_stalled_steps, step_share=step_share,
    )
    used = [name for name, given in (
        ("an objective", objective is not None), ("--resume", resume), ("--model", model),
        ("--allow", bool(allow)), ("--pass-env", bool(pass_env)), ("a limit", bool(limits.typed())),
        ("--claude-bin", claude_bin != "claude"), ("--notify-cmd", notify_cmd is not None),
    ) if given]
    if stop or status:
        if stop and status or used or reply is not None:
            _refuse("--stop and --status take only --goal (and --run-id for --status)")
        code = run_command.stop_or_status(stop=stop, cwd=Path.cwd(), goal_id=goal, run_id=run_id,
                                          out=echo_safely, err=_echo_err)
        raise typer.Exit(code)
    if unattended or reply is not None:  # --reply goes on with a run, as --resume does
        if adapter != "auto":
            _refuse("--adapter is for the printed instruction; an unattended run uses Claude Code")
        options = run_command.RunOptions(
            objective=objective, goal_id=goal, run_id=run_id, resume=resume, limits=limits,
            model=model, allow=tuple(allow or ()), pass_env=tuple(pass_env or ()),
            claude_bin=claude_bin, reply=reply, notify_cmd=notify_cmd,
        )
        code = run_command.start_run(options, cwd=Path.cwd(), environ=os.environ,
                                     out=echo_safely, err=_echo_err)
        raise typer.Exit(code)
    if used or goal is not None or run_id is not None:
        _refuse(f"{', '.join(used) or '--goal and --run-id'} only work with --unattended")

    def inner():
        snapshot = load_active_snapshot(Path.cwd())
        typer.echo(build_mode_a_plan(snapshot, adapter).prompt)

    _handle(inner)


def echo_safely(text: str, err: bool = False) -> None:
    """`typer.echo`, except that it never raises on what the stream cannot encode: that is
    shown as an ASCII escape (`run_command.encodable`), the rest is printed as it is. Every line
    `goals run` prints goes through it, since a run's reason holds text from a session."""
    stream = sys.stderr if err else sys.stdout
    typer.echo(run_command.encodable(text, getattr(stream, "encoding", None)), err=err)


def _echo_err(text: str) -> None:
    echo_safely(text, err=True)


def _refuse(text: str) -> None:
    typer.secho(f"Refused: {text}", fg=typer.colors.RED, err=True)
    raise typer.Exit(run_command.EXIT_REFUSED)


@app.command(rich_help_panel="Advanced building blocks")
def validate(
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Also fail on dangling causal refs and artifact hash mismatches.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Validate active goal state and registry files."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        goal_dir = (
            Path(snapshot.topology.worktree_path) / ".agent-workflow" / "goals" / snapshot.goal_id
        )
        registries = validate_registries(Path.cwd())
        report = build_audit_report(
            goal_dir,
            worktree=Path(snapshot.topology.worktree_path),
            strict=strict,
            registry_count=len(registries),
        )
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_audit_report(report))
        if not report.passed:
            raise typer.Exit(1)

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def lineage(
    event: Optional[str] = typer.Option(None, "--event", help="Show lineage for an event id."),
    phase: Optional[str] = typer.Option(None, "--phase", help="Show recent lineage for a phase id."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show why an event or phase exists by walking causal event links."""

    def run():
        if bool(event) == bool(phase):
            raise GoalsError("Provide exactly one of --event or --phase.")
        snapshot = load_active_snapshot(Path.cwd())
        goal_dir = (
            Path(snapshot.topology.worktree_path) / ".agent-workflow" / "goals" / snapshot.goal_id
        )
        events = EventStore(goal_dir).read_events()
        result = build_event_lineage(events, event) if event else build_phase_lineage(events, phase or "")
        if json_output:
            typer.echo(result.model_dump_json(indent=2))
        else:
            typer.echo(render_lineage(result))

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def doctor() -> None:
    """Inspect the active goal for common state/worktree problems."""

    def run():
        claim_worktree(Path.cwd())
        typer.echo("Doctor check passed.")

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def repair() -> None:
    """Rebuild the derived goal snapshot from events."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        goal_dir = (
            Path(snapshot.topology.worktree_path) / ".agent-workflow" / "goals" / snapshot.goal_id
        )
        store = EventStore(goal_dir)
        repaired = store.snapshot()
        atomic_write_text(store.snapshot_path, repaired.model_dump_json(indent=2) + "\n")
        typer.echo("Repaired derived snapshot from event log.")

    _handle(run)


@app.command(rich_help_panel="Advanced building blocks")
def cleanup() -> None:
    """Report cleanup candidates. V1 is conservative and does not delete worktrees."""
    typer.echo("Cleanup is report-only in v1. Remove goal worktrees manually after review.")


@app.command(rich_help_panel="Advanced building blocks")
def simulate(
    strict: bool = typer.Option(
        False, "--strict", help="Exit non-zero when a simulation scenario fails."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Run disposable workflow simulations for regression coverage."""

    report = run_simulations()
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(render_simulation_report(report))
    if strict and not report.passed:
        raise typer.Exit(1)


@adapter_app.command("check")
def adapter_check_command(name: str) -> None:
    """Check whether a native goal-loop adapter is available."""
    ok, detail = adapter_check(name)
    typer.echo(f"{name}: {'ok' if ok else 'not ready'} - {detail}")
    if not ok:
        raise typer.Exit(1)


@architecture_app.command("show")
def architecture_show() -> None:
    """Regenerate and print the active goal architecture Markdown path."""

    def run():
        typer.echo(str(emit_architecture(Path.cwd())))

    _handle(run)


@architecture_app.command("brief")
def architecture_brief(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show a compact architecture review brief for the active goal."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        architecture = architecture_for_snapshot(snapshot)
        brief = build_architecture_brief(architecture)
        if json_output:
            typer.echo(brief.model_dump_json(indent=2))
        else:
            typer.echo(render_architecture_brief(brief))

    _handle(run)


@architecture_app.command("check")
def architecture_check(
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when architecture/code issues are found.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Check whether architecture notes match changed files and code surfaces."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        report = analyze_code_architecture(snapshot, Path.cwd())
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_architecture_check_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@architecture_app.command("update")
def architecture_update(
    file: Path = typer.Option(..., "--file", "-f", help="Read architecture JSON from a file."),
) -> None:
    """Record a project-specific architecture map for the active goal."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        architecture = _load_json_model(None, file, GoalArchitectureMap)
        append_event(
            Path.cwd(),
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.ARCHITECTURE_UPDATED,
                payload={"architecture": architecture.model_dump()},
            ),
        )
        architecture_path = emit_architecture(Path.cwd())
        emit_dashboard(Path.cwd())
        typer.echo(f"Updated architecture map: {architecture_path}")

    _handle(run)


@memory_app.command("record")
def memory_record(
    note: str,
    area: str = typer.Option("other", help="phase, skill, gate, decision, docs, test, etc."),
    kind: str = typer.Option("friction", help="friction, gap, learning, or success."),
    severity: str = typer.Option("medium", help="low, medium, or high."),
    phase: Optional[str] = typer.Option(None, help="Phase id related to the observation."),
    evidence: Optional[list[str]] = typer.Option(None, "--evidence", help="Evidence reference."),
) -> None:
    """Record reusable friction, gaps, learnings, or successes."""

    def run():
        snapshot = _optional_snapshot(Path.cwd())
        phase_id = phase or (snapshot.current_phase if snapshot is not None else None)
        refs = list(evidence or [])
        if snapshot is not None:
            # Point the new note back at the goal's latest event for this phase.
            events = EventStore(active_goal_dir(Path.cwd())).read_events()
            source = latest_event_ref(events, phase_id)
            if source and source not in refs:
                refs.append(source)
        entry = SelfEvolutionEntry(
            kind=_validate_choice(kind, {"friction", "gap", "learning", "success"}, "kind"),  # type: ignore[arg-type]
            area=_validate_choice(
                area,
                {
                    "adapter",
                    "architecture",
                    "dashboard",
                    "decision",
                    "docs",
                    "ecosystem",
                    "gate",
                    "phase",
                    "safety",
                    "skill",
                    "test",
                    "other",
                },
                "area",
            ),  # type: ignore[arg-type]
            note=note,
            severity=_validate_choice(severity, {"low", "medium", "high"}, "severity"),  # type: ignore[arg-type]
            goal_id=snapshot.goal_id if snapshot is not None else "",
            phase_id=phase_id,
            evidence_refs=refs,
        )
        memory = append_memory_entry(Path.cwd(), entry, snapshot)
        suggestions = derive_memory_suggestions(memory)
        typer.echo(f"Recorded memory: {entry.entry_id}")
        visible = [suggestion for suggestion in suggestions if suggestion.user_visible]
        if visible:
            typer.echo(render_memory_suggestions(visible[:3]))

    _handle(run)


@memory_app.command("suggest")
def memory_suggest(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show self-evolution suggestions derived from repeated friction."""

    def run():
        snapshot = _optional_snapshot(Path.cwd())
        memory = load_memory(Path.cwd(), snapshot)
        suggestions = derive_memory_suggestions(memory)
        if json_output:
            typer.echo(json.dumps([item.model_dump(mode="json") for item in suggestions], indent=2))
        else:
            typer.echo(render_memory_suggestions(suggestions))
            typer.echo(f"Memory file: {memory_path(Path.cwd(), snapshot)}")

    _handle(run)


@memory_app.command("absorb")
def memory_absorb() -> None:
    """Absorb active goal gaps, blockers, failed reviews, and learnings into memory."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        entries = absorb_goal_memory(Path.cwd(), snapshot)
        suggestions = derive_memory_suggestions(load_memory(Path.cwd(), snapshot))
        typer.echo(f"Absorbed {len(entries)} new memory entries.")
        visible = [suggestion for suggestion in suggestions if suggestion.user_visible]
        if visible:
            typer.echo(render_memory_suggestions(visible[:5]))

    _handle(run)


@memory_app.command("sync")
def memory_sync(
    source: Path = typer.Argument(
        ...,
        help="Another Goals project root or .agent-workflow/self-evolution/memory.json file.",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="Import sanitized suggestions into this project's local memory.",
    ),
    include_private: bool = typer.Option(
        False,
        "--include-private",
        help="Include source summaries and evidence refs. Off by default for privacy.",
    ),
    limit: int = typer.Option(20, "--limit", min=1, help="Maximum suggestions to inspect."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Plan or apply sanitized memory imports from another Goals project."""

    def run():
        snapshot = _optional_snapshot(Path.cwd())
        plan = plan_memory_sync(
            Path.cwd(),
            source,
            snapshot,
            include_private=include_private,
            limit=limit,
        )
        result = apply_memory_sync(Path.cwd(), plan, snapshot) if apply_changes else plan
        if json_output:
            typer.echo(result.model_dump_json(indent=2))
        else:
            typer.echo(render_memory_sync_plan(result))

    _handle(run)


@user_app.command("show")
def user_show(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show private global user memory."""

    def run():
        memory = load_user_memory()
        if json_output:
            typer.echo(memory.model_dump_json(indent=2))
        else:
            typer.echo(render_user_memory(memory))
            unreadable = unreadable_observation_lines()
            if unreadable:
                typer.echo(
                    f"\nWarning: {len(unreadable)} line(s) in {observations_path()} "
                    "weren't recognized as observations and are being ignored. "
                    "Fix or remove them so nothing is lost silently:",
                    err=True,
                )
                for line in unreadable[:10]:
                    typer.echo(f"  {line}", err=True)

    _handle(run)


@user_app.command("digest")
def user_digest(
    goal: str = typer.Option("current", "--goal", help="'current' or a goal id."),
) -> None:
    """Surface what Goals learned for goal execution, the way it does at goal end."""

    def run():
        goal_id = _resolve_user_goal_id(goal)
        digest = build_goal_memory_digest(goal_id)
        typer.echo(digest.rstrip() if digest else "No goal-execution memory recorded yet.")

    _handle(run)


@user_app.command("record")
def user_record(
    preference: str,
    area: str = typer.Option(
        "decision",
        help="risk, communication, workflow, technical, decision, or other.",
    ),
) -> None:
    """Add a standing preference (appended to your editable preferences.md)."""

    def run():
        pref = add_preference(_user_area(area), preference)
        typer.echo(f"Recorded preference [{pref.area}]: {pref.text}")
        typer.echo(f"Edit it any time: {preferences_path()}")

    _handle(run)


@user_app.command("import-insights")
def user_import_insights(
    file: Path = typer.Option(..., "--file", "-f", help="Read Claude /insights text from a file, or '-' for stdin."),
    area: str = typer.Option(
        "decision",
        help="risk, communication, workflow, technical, decision, or other.",
    ),
) -> None:
    """Import a Claude Code /insights summary as standing preferences."""

    def run():
        if str(file) == "-":
            text = sys.stdin.read()
        else:
            try:
                text = file.read_text(encoding="utf-8")
            except OSError as exc:
                raise GoalsError(f"Could not read {file}: {exc}") from exc
        added = preferences_from_insights(text, area=_user_area(area))
        if not added:
            raise GoalsError("No usable insight statements found.")
        typer.echo(f"Imported {len(added)} preference(s) from Claude insights.")
        typer.echo(render_user_memory())

    _handle(run)


@user_app.command("interview")
def user_interview(
    goal: str = typer.Option("current", "--goal", help="'current' or a goal id."),
    answers: Optional[list[str]] = typer.Option(
        None,
        "--answer",
        "-a",
        help="Interview answer. Repeat exactly three times.",
    ),
) -> None:
    """Record the three-question post-goal interview as standing preferences."""

    def run():
        goal_id = _resolve_user_goal_id(goal)
        collected = list(answers or [])
        if not collected and sys.stdin.isatty():
            collected = [typer.prompt(question) for question in INTERVIEW_QUESTIONS]
        prefs = record_interview_answers(goal_id, collected)
        typer.echo(f"Recorded {len(prefs)} preference(s) from the post-goal interview.")
        typer.echo(render_user_memory())

    _handle(run)


@user_app.command("forget")
def user_forget(
    text: Optional[str] = typer.Argument(None, help="Preference text to forget (substring match)."),
    all_prefs: bool = typer.Option(False, "--all", help="Forget all preferences."),
    purge: bool = typer.Option(False, "--purge", help="Delete the memory files when used with --all."),
) -> None:
    """Remove standing preferences (you can also just edit preferences.md)."""

    def run():
        if all_prefs:
            removed = forget_preference("--all", purge=purge)
            if purge:
                typer.echo("Purged user memory files.")
            else:
                typer.echo(f"Forgot {len(removed)} preference(s).")
            return
        if not text:
            raise GoalsError("Provide preference text to forget, or use --all.")
        removed = forget_preference(text)
        if not removed:
            typer.echo(f"No preference matched: {text}")
            return
        typer.echo(f"Forgot {len(removed)} preference(s) matching '{text}':")
        for item in removed:
            typer.echo(f"  - {item}")

    _handle(run)


@permission_app.command("check")
def permission_check(
    name: str = typer.Argument(..., help="Tool, command, or action being considered."),
    kind: str = typer.Option(
        "command",
        help="skill, plugin, adapter, agent, gate, command, or other.",
    ),
    action: str = typer.Option("", help="Plain-language action being considered."),
    label: str = typer.Option("", help="Optional display label."),
    reason: str = typer.Option("", help="Why the agent wants to use it."),
    command_hint: str = typer.Option("", help="Optional command or usage hint."),
    requires_user_approval: bool = typer.Option(
        False,
        "--requires-user-approval",
        help="Treat existing tool metadata as approval-required when no policy matches.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when the policy says to ask the user or stop.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Check whether a tool or action can stay with the agent."""

    def run():
        subject_kind = _validate_choice(
            kind,
            {"skill", "plugin", "adapter", "agent", "gate", "command", "other"},
            "kind",
        )
        decision = decide_permission(
            Path.cwd(),
            subject_kind=subject_kind,
            subject_name=name,
            action=action,
            label=label,
            reason=reason,
            command_hint=command_hint,
            fallback_needs_user=requires_user_approval,
        )
        report = PermissionPolicyReport(
            summary=(
                f"Checked {decision.subject_kind} {decision.subject_name}: "
                f"{decision.decision} ({decision.risk})."
            ),
            decisions=[decision],
            user_questions=[decision.user_question] if decision.user_question else [],
            agent_actions=[decision.agent_action] if decision.agent_action else [],
        )
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_permission_report(report))
        if strict and (decision.needs_user or decision.unsafe):
            raise typer.Exit(1)

    _handle(run)


@source_app.command("add")
def source_add(
    title: str,
    locator: str = typer.Option("", help="URL, file name, interview id, or other locator."),
    source_type: str = typer.Option(
        "other", help="url, file, interview, dataset, document, observation, other."
    ),
    summary: str = typer.Option("", help="Short plain-language source summary."),
    credibility: str = typer.Option("medium", help="low, medium, or high."),
    claim: Optional[str] = typer.Option(None, help="Optional claim supported by this source."),
    confidence: float = typer.Option(0.0, help="Confidence for the optional claim."),
    added_at: Optional[str] = typer.Option(
        None,
        "--added-at",
        help="Optional ISO-8601 timestamp for when the source was collected.",
    ),
) -> None:
    """Record source evidence for research, business, or technical claims."""

    def run():
        source = SourceRecord(
            title=title,
            locator=locator,
            source_type=_validate_choice(
                source_type,
                {"url", "file", "interview", "dataset", "document", "observation", "other"},
                "source_type",
            ),  # type: ignore[arg-type]
            summary=summary,
            credibility=_validate_choice(credibility, {"low", "medium", "high"}, "credibility"),  # type: ignore[arg-type]
            **({"added_at": added_at} if added_at else {}),
        )
        claims = []
        if claim:
            claims.append(
                SourceClaim(
                    claim=claim,
                    source_ids=[source.source_id],
                    confidence=confidence,
                )
            )
        record_source(Path.cwd(), source, claims=claims)
        typer.echo(f"Recorded source: {source.source_id}")

    _handle(run)


@source_app.command("freshness")
def source_freshness(
    max_age_days: Optional[int] = typer.Option(
        None,
        "--max-age-days",
        help="Override the default freshness window for every source.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when stale or unverifiable sources are found.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Check whether recorded sources are fresh enough to rely on."""

    def run():
        if max_age_days is not None and max_age_days < 1:
            raise GoalsError("max-age-days must be greater than 0.")
        report = source_freshness_workflow(Path.cwd(), max_age_days=max_age_days)
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_source_freshness_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@tools_app.command("doctor")
def tools_doctor(
    record: bool = typer.Option(
        False,
        "--record",
        help="Record the tool health snapshot in the active goal.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when no usable native or browser capability is found.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Check native-agent and browser/tool capability health."""

    def run():
        report = tool_doctor(Path.cwd(), record=record)
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_tool_health_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@source_app.command("list")
def source_list(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """List source evidence and source-backed claims for the active goal."""

    def run():
        report = source_list_workflow(Path.cwd())
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "sources": [source.model_dump(mode="json") for source in report.sources],
                        "claims": [claim.model_dump(mode="json") for claim in report.claims],
                    },
                    indent=2,
                )
            )
        else:
            snapshot = load_active_snapshot(Path.cwd())
            typer.echo("Sources:")
            typer.echo(render_source_summary(snapshot))
            typer.echo("Claims:")
            typer.echo(render_claim_summary(snapshot))

    _handle(run)


@decision_app.command("explain")
def decision_explain(
    file: Path = typer.Option(..., "--file", "-f", help="Read decision JSON from a file."),
    level: str = typer.Option("basic", help="basic, detailed, or technical."),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Explain a decision using the active goal history."""

    def run():
        if level not in {"basic", "detailed", "technical"}:
            raise GoalsError("level must be basic, detailed, or technical.")
        decision = _load_json_model(None, file, Decision)
        explanation = explain_decision_workflow(
            Path.cwd(),
            decision,
            level=level,  # type: ignore[arg-type]
            personalization=_personalization_or_none(),
        )
        if json_output:
            typer.echo(explanation.model_dump_json(indent=2))
        else:
            typer.echo(explanation.markdown)
            if not explanation.surfaced_to_user:
                typer.echo("\nAgent note: this does not need to interrupt the user.")

    _handle(run)


@decision_app.command("record")
def decision_record(
    question: str = typer.Argument(..., help="The question or choice that was decided."),
    choice: str = typer.Option(..., "--choice", help="What was chosen."),
    why: str = typer.Option("", "--why", help="Why this choice was made."),
    by: str = typer.Option("user", "--by", help="Who decided: user or agent."),
    reversible: bool = typer.Option(
        True, "--reversible/--irreversible", help="Whether the choice can be undone."
    ),
    phase: Optional[str] = typer.Option(
        None, "--phase", help="Phase this decision belongs to (e.g. P2)."
    ),
    evidence: Optional[list[str]] = typer.Option(
        None, "--evidence", help="Evidence reference. Repeat for multiple refs."
    ),
    profile_claim: Optional[list[str]] = typer.Option(
        None, "--profile-claim", help="User-memory claim id used for this decision."
    ),
    confidence: float = typer.Option(0.0, "--confidence", min=0.0, max=1.0),
    private: bool = typer.Option(
        False,
        "--private",
        help="Keep this decision on this goal only; don't copy it into your cross-project memory.",
    ),
) -> None:
    """Record a decision the user (or agent) made, building the judgement log.

    Decisions happen in the agent conversation, not on the read-only dashboard.
    Call this when a judgement is made so the dashboard can show what was decided
    and why — the durable history behind the goal.
    """

    def run():
        report = record_decision_workflow(
            Path.cwd(),
            question=question,
            choice=choice,
            decided_by=_validate_choice(by, {"user", "agent"}, "by"),  # type: ignore[arg-type]
            why=why,
            reversible=reversible,
            phase_id=phase,
            evidence_refs=evidence or [],
            profile_claim_ids=profile_claim or [],
            confidence=confidence,
            private=private,
        )
        if report.warning:
            typer.echo(report.warning, err=True)
        typer.echo(f"Recorded decision: {report.record.judgement_id}")

    _handle(run)


@decision_app.command("brief")
def decision_brief(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show the important user decisions in a compact plain-language brief."""

    def run():
        brief = decision_brief_workflow(Path.cwd(), _personalization_or_none())
        if json_output:
            typer.echo(brief.model_dump_json(indent=2))
        else:
            typer.echo(render_decision_brief(brief))

    _handle(run)


@assess_app.command("assume")
def assess_assume(
    statement: str = typer.Argument(..., help="Plain-English assumption: 'I'm assuming X'."),
    building: Optional[str] = typer.Option(None, "--building", help="What's being built (the X)."),
    toward: Optional[str] = typer.Option(
        None, "--toward", help="The sub-problem this works toward (the Y)."
    ),
    depends: Optional[bool] = typer.Option(
        None,
        "--depends/--no-depends",
        help="Mark load-bearing: the solution depends on this assumption holding.",
    ),
    status: Optional[str] = typer.Option(
        None, "--status", help="holding, validated, or broken (default: holding)."
    ),
    phase: Optional[str] = typer.Option(None, "--phase", help="Phase this belongs to (e.g. P2)."),
    college: Optional[str] = typer.Option(
        None, "--college", help="Optional richer framing for a college reader."
    ),
    hobbyist: Optional[str] = typer.Option(
        None, "--hobbyist", help="Optional framing for a hobbyist/tinkerer."
    ),
    reversible: Optional[bool] = typer.Option(
        None, "--reversible/--irreversible", help="Whether the assumption is cheap to revisit."
    ),
    assumption_id: Optional[str] = typer.Option(
        None, "--id", help="Reuse an id to update an existing assumption (e.g. flip to broken)."
    ),
    confidence: Optional[float] = typer.Option(None, "--confidence", min=0.0, max=1.0),
) -> None:
    """Record (or update) an assumption the agent is leaning on while building.

    This is PACERS' *Assess* — hunting the assumptions a plan depends on. The
    ``statement`` should read at a high-school level; ``--college``/``--hobbyist``
    only add framing for those readers. Re-run with the same ``--id`` to update an
    assumption (e.g. ``--status broken``) without duplicating it — options you
    leave out keep their recorded values, so an update can't quietly drop
    ``--depends`` or move the assumption to another phase.
    """

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        prior = next(
            (a for a in snapshot.assumptions if a.assumption_id == assumption_id), None
        )

        def keep(value, field: str, default):
            if value is not None:
                return value
            return getattr(prior, field) if prior is not None else default

        notes = dict(prior.audience_notes) if prior is not None else {}
        if college is not None:
            notes["college"] = college
        if hobbyist is not None:
            notes["hobbyist"] = hobbyist
        notes = {key: value for key, value in notes.items() if value}
        depends_on = keep(depends, "depends_on", False)
        # Attribute to a phase so the review gate can require a falsifier for a
        # load-bearing assumption. Without this, a `--depends` assumption recorded
        # with no `--phase` would have phase_id=None, match no phase, and silently
        # escape the gate entirely.
        phase_id = keep(phase, "phase_id", snapshot.current_phase)
        # An unknown --phase would match no gate, so a load-bearing assumption
        # tagged to it would silently never be enforced (e.g. P3 on a 2-phase loop).
        valid_phases = [p.phase_id for p in snapshot.phases]
        if phase is not None and phase not in valid_phases:
            raise GoalsError(
                f"Unknown phase id: {phase}. Valid phases: {', '.join(valid_phases) or 'none'}."
            )
        if depends_on and phase_id is None:
            raise GoalsError(
                "A load-bearing (--depends) assumption must belong to a phase so the gate "
                "can require a falsifier for it. Pass --phase, or record it while a phase is "
                "active. (Use --no-depends for an assumption that isn't load-bearing.)"
            )
        fields = dict(
            statement=statement,
            building=keep(building, "building", ""),
            toward=keep(toward, "toward", ""),
            depends_on=depends_on,
            status=_validate_choice(keep(status, "status", "holding"), {"holding", "validated", "broken"}, "status"),  # type: ignore[arg-type]
            confidence=keep(confidence, "confidence", 0.0),
            reversible=keep(reversible, "reversible", True),
            phase_id=phase_id,
            audience_notes=notes,
        )
        if assumption_id is not None:
            fields["assumption_id"] = assumption_id
        assumption = Assumption(**fields)
        append_event(
            Path.cwd(),
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.ASSUMPTION_RECORDED,
                payload={"assumption": assumption.model_dump()},
            ),
        )
        typer.echo(f"Recorded assumption: {assumption.assumption_id} ({assumption.status})")

    _handle(run)


@assess_app.command("pain")
def assess_pain(
    statement: str = typer.Argument(
        ..., help="What's hard or annoying for the user today, in plain words."
    ),
    pain_id: Optional[str] = typer.Option(
        None, "--id", help="Reuse an id to reword an existing pain point."
    ),
) -> None:
    """Record a pain point — what hurts the user today (Discovery).

    The *why* behind the goal, captured before any solution. Stays on this
    machine: never exported to `.goals/` or copied into user memory.
    """

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        prior = next((p for p in snapshot.pain_points if p.pain_id == pain_id), None)
        if pain_id is not None and prior is None:
            raise GoalsError(f"Unknown pain point id: {pain_id}.")
        if prior is not None and prior.statement != statement:
            _refuse_reword_after_yes(snapshot, pain_id)
        _ensure_alignment_check(snapshot)
        pain = PainPoint(statement=statement, **({"pain_id": pain_id} if pain_id else {}))
        append_event(
            Path.cwd(),
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.PAIN_POINT_RECORDED,
                payload={"pain_point": pain.model_dump()},
            ),
        )
        typer.echo(f"Recorded pain point: {pain.pain_id}")

    _handle(run)


@assess_app.command("want")
def assess_want(
    statement: str = typer.Argument(
        ..., help="How the finished thing should feel or behave, in plain words."
    ),
    proof: Optional[str] = typer.Option(
        None,
        "--proof",
        help="auto (an automated check can prove it) or user (only the user can judge it).",
    ),
    phase: Optional[str] = typer.Option(
        None,
        "--phase",
        help="Phase that proves it. Required for auto; for user it defaults to the last phase.",
    ),
    property_id: Optional[str] = typer.Option(
        None, "--id", help="Reuse an id to reword an existing desired property."
    ),
) -> None:
    """Record a desired property — how the result should feel — and how it's proven.

    --proof auto: that phase's review needs an automated check, run by
    goals phase verify, whose covers is this property's id. --proof user: adds a
    user checkpoint (same id) to that phase — the last one unless --phase says
    otherwise — asked once there's something to try and closed on the user's
    reply (or --unverified, shown as not verified). A property can't be bound to
    a phase that's already accepted, and to change what the user wants after
    they've confirmed it, revise Discovery with them.
    """

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        prior = None
        if property_id is not None:
            prior = next(
                (w for w in snapshot.desired_properties if w.property_id == property_id), None
            )
            if prior is None:
                raise GoalsError(f"Unknown desired property id: {property_id}.")
            if prior.status == "superseded":
                raise GoalsError(
                    f"{property_id} was set aside when Discovery was revised; record it as a new "
                    "property (and ask the user about it) instead of reviving the old one."
                )
            if prior.statement != statement:
                _refuse_reword_after_yes(snapshot, property_id)
        chosen = proof if proof is not None else (prior.proof if prior else None)
        if chosen is None:
            raise GoalsError(
                "Say how it's proven: --proof auto (an automated check can show it) or "
                "--proof user (only the user can judge it)."
            )
        chosen = _validate_choice(chosen, {"auto", "user"}, "proof")
        if prior is not None and chosen != prior.proof:
            raise GoalsError(
                f"{prior.property_id} is proven by {prior.proof}; record a new property instead "
                "of changing how an existing one is proven."
            )
        valid_phases = [p.phase_id for p in snapshot.phases]
        if not valid_phases:
            raise GoalsError("This goal has no phases to prove a desired property in.")
        if prior is not None and phase is not None and phase != prior.phase_id:
            raise GoalsError(
                f"{prior.property_id} is proven in {prior.phase_id}; record a new property to "
                "prove it elsewhere."
            )
        bound = phase if phase is not None else (prior.phase_id if prior else None)
        if bound is None and chosen == "user":
            bound = valid_phases[-1]
        if bound is None:
            raise GoalsError(
                "An auto-proven property needs --phase: the phase whose automated checks prove "
                "it (P3, Execute, in the default Confirm → Inspect → Execute → Review arc)."
            )
        if bound not in valid_phases:
            raise GoalsError(
                f"Unknown phase id: {bound}. Valid phases: {', '.join(valid_phases)}."
            )
        bound_phase = next(p for p in snapshot.phases if p.phase_id == bound)
        if chosen == "user" and bound == valid_phases[0] and len(valid_phases) > 1:
            raise GoalsError(
                f"A property only the user can judge is checked once there's something to try, "
                f"not in {bound} while Discovery is still settling what to build. Leave --phase "
                "off to check it in the last phase."
            )
        if bound_phase.status == PhaseStatus.ACCEPTED:
            raise GoalsError(
                f"{bound} is already accepted, so nothing would ever check this property. "
                "Bind it to a phase that's still ahead."
            )
        wanted = DesiredProperty(
            statement=statement,
            proof=chosen,
            phase_id=bound,
            **({"property_id": property_id} if property_id else {}),
        )
        _ensure_alignment_check(snapshot)
        if chosen == "user":
            # The checkpoint goes first: if the second write fails, the goal is
            # blocked on a check with no property, never a property with no check.
            _record_property_check(snapshot, wanted, reworded=prior is not None and prior.statement != statement)
        append_event(
            Path.cwd(),
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.DESIRED_PROPERTY_RECORDED,
                payload={"property": wanted.model_dump()},
            ),
        )
        how = (
            f"proven by an automated check in {bound}"
            if chosen == "auto"
            else f"the user confirms it in {bound} (checkpoint {wanted.property_id})"
        )
        typer.echo(f"Recorded desired property: {wanted.property_id} — {how}")

    _handle(run)


def _record_goal_setting(event_type: EventType, payload: dict) -> GoalSnapshot:
    snapshot = load_active_snapshot(Path.cwd())
    return append_event(
        Path.cwd(), Event(goal_id=snapshot.goal_id, event_type=event_type, payload=payload)
    )


@assess_app.command("kind")
def assess_kind(
    kind: str = typer.Argument(
        ...,
        help="research (the goal asks for an answer, review or evaluation) or build.",
    ),
) -> None:
    """Say whether the goal asks for an answer or for a built thing."""

    def run():
        chosen = _validate_choice(kind, {"research", "build"}, "kind")
        note = ""
        if chosen == "build":
            refusal, note = build_relabel_check(Path.cwd())
            if refusal:
                raise GoalsError(refusal)
        snapshot = _record_goal_setting(EventType.GOAL_KIND_RECORDED, {"kind": chosen})
        typer.echo(f"Recorded goal kind: {chosen}")
        if note:
            typer.echo(note)
        if chosen == "research" and not snapshot.decision_at_stake:
            typer.echo(
                'Next: `goals assess decision "<the decision that changes with the answer>"`.'
            )

    _handle(run)


@assess_app.command("decision")
def assess_decision(
    decision: str = typer.Argument(
        ..., help="The decision that changes with the answer, in plain words."
    ),
) -> None:
    """Record which decision the answer supports (research goals need one)."""

    def run():
        text = decision.strip()
        if not text:
            raise GoalsError("Name the decision that changes with the answer.")
        _record_goal_setting(EventType.DECISION_AT_STAKE_RECORDED, {"decision": text})
        typer.echo("Recorded the decision the answer supports.")

    _handle(run)


@assess_app.command("budget")
def assess_budget(
    tokens: int = typer.Option(
        ..., "--tokens", help="Billed tokens a session may use, cache reads included."
    ),
    hours: float = typer.Option(..., "--hours", help="Hours the goal may take."),
    finish: str = typer.Option(..., "--finish", help="The condition that ends the goal."),
) -> None:
    """Record what the goal may spend and what ends it (needed before Execute).

    The Stop hook warns once at a quarter and once at half of the tokens. It never stops
    on them: only your GOALS_MAX_TOKENS is a ceiling. Run it again to change the budget.
    """

    def run():
        if not finish.strip():
            raise GoalsError("--finish needs the condition that ends the goal.")
        try:
            budget = GoalBudget(tokens=tokens, hours=hours, finish=finish.strip())
        except ValidationError as exc:
            raise GoalsError("--tokens and --hours must be numbers above zero.") from exc
        _record_goal_setting(EventType.BUDGET_RECORDED, {"budget": budget.model_dump()})
        typer.echo(f"Recorded budget: {budget.tokens} tokens, {budget.hours:g} h")

    _handle(run)


@assess_app.command("precondition")
def assess_precondition(
    command: str = typer.Argument(
        ..., help="A command that fails when the question cannot be decided here."
    ),
    question: str = typer.Option(..., "--for", help="The question that depends on it."),
    precondition_id: Optional[str] = typer.Option(
        None, "--id", help="Reuse an id to correct an existing precondition."
    ),
) -> None:
    """Record a precondition; the P2 review runs it and blocks Execute when it fails."""

    def run():
        if not command.strip() or not question.strip():
            raise GoalsError("A precondition needs a command and the question it serves (--for).")
        if is_empty_check(command):
            raise GoalsError(
                "That command always succeeds, so it would wave the question through. A "
                "precondition must fail when the data or tool is missing, for example "
                "`test -f sales.csv`."
            )
        if "pipefail" in command:
            raise GoalsError(
                "Goals runs every precondition under bash with pipefail set, so that a pipe "
                "fails when any part of it fails. A command that names pipefail can only "
                "weaken that, so leave it out. (This guards against an accident; it is not a "
                "lock.)"
            )
        snapshot = load_active_snapshot(Path.cwd())
        if precondition_id is not None and precondition_id not in {
            p.precondition_id for p in snapshot.preconditions
        }:
            raise GoalsError(f"Unknown precondition id: {precondition_id}.")
        precondition = Precondition(
            command=command.strip(),
            question=question.strip(),
            **({"precondition_id": precondition_id} if precondition_id else {}),
        )
        _record_goal_setting(
            EventType.PRECONDITION_RECORDED, {"precondition": precondition.model_dump()}
        )
        typer.echo(f"Recorded precondition: {precondition.precondition_id}")

    _handle(run)


def _discovery_confirmed(snapshot: GoalSnapshot) -> bool:
    """Has the user closed the first phase's understanding check (said yes, or skipped)?"""
    if not snapshot.phases:
        return False
    return any(
        c.kind == CheckpointKind.UNDERSTANDING
        and c.status in (CheckpointStatus.PASSED, CheckpointStatus.WAIVED)
        for c in snapshot.phases[0].checkpoints
    )


def _refuse_reword_after_yes(snapshot: GoalSnapshot, record_id: str) -> None:
    if _discovery_confirmed(snapshot):
        raise GoalsError(
            f"The user confirmed Discovery with {record_id} worded as it is. To change what "
            "they want, run `goals assess revise --reason ...` and ask them again."
        )


def _ensure_alignment_check(snapshot: GoalSnapshot) -> None:
    """Discovery records need the user's yes: make sure the first phase asks for it.

    Created pending (and user-owned) on the first Discovery record, so the first
    phase can't be accepted until the user answers — an agent can't skip the
    alignment gate by never recording it, or by recording it as a custom check.
    """
    if not snapshot.phases:
        return
    first = snapshot.phases[0]
    if first.status == PhaseStatus.ACCEPTED:
        return
    if any(c.kind == CheckpointKind.UNDERSTANDING for c in first.checkpoints):
        return
    record_checkpoint_workflow(
        Path.cwd(),
        first.phase_id,
        "alignment",
        kind=CheckpointKind.UNDERSTANDING,
        status=CheckpointStatus.PENDING,
        title="Does this match what you want to build?",
        summary="Discovery's yes: ask once the pain, wants, and approach are recorded.",
    )


def _record_property_check(
    snapshot: GoalSnapshot, wanted: DesiredProperty, *, reworded: bool = False
) -> None:
    phase = next(p for p in snapshot.phases if p.phase_id == wanted.phase_id)
    existing = next((c for c in phase.checkpoints if c.checkpoint_id == wanted.property_id), None)
    if existing is not None and existing.status in (CheckpointStatus.PASSED, CheckpointStatus.WAIVED):
        if reworded:
            raise GoalsError(
                f"The user already answered {wanted.property_id} as worded; record a new property "
                "(and ask them) instead of changing what they agreed to."
            )
        return
    status = None if existing is not None else CheckpointStatus.PENDING
    if reworded and existing is not None and checkpoint_is_asked(existing):
        status = CheckpointStatus.NEEDS_USER  # a changed question needs a fresh answer
    record_checkpoint_workflow(
        Path.cwd(),
        wanted.phase_id,
        wanted.property_id,
        kind=CheckpointKind.HUMAN_VALIDATION,
        status=status,
        title=f"Ask the user: {wanted.statement}",
        summary="A desired property only the user can judge. Ask once there's something "
        "to try, then close it on their reply.",
    )


@assess_app.command("revise")
def assess_revise(
    reason: str = typer.Option(
        ..., "--reason", help="What changed in the user's understanding, in plain words."
    ),
) -> None:
    """Start Discovery over when the user's understanding shifts mid-goal.

    Supersedes the recorded pain points and desired properties, reopens the first
    phase for a fresh "yes" from the user, and sends phases already accepted back
    for review against the new framing. Then redo Discovery with them.
    """

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        revision = DiscoveryRevision(reason=reason)
        updated = append_event(
            Path.cwd(),
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.DISCOVERY_REVISED,
                payload={"revision": revision.model_dump()},
            ),
        )
        superseded = sum(1 for w in snapshot.desired_properties if w.status == "active")
        superseded += sum(1 for p in snapshot.pain_points if p.status == "active")
        rereview = [
            p.phase_id for p in updated.phases[1:] if p.status == PhaseStatus.NEEDS_REVIEW
        ]
        first = updated.phases[0].phase_id if updated.phases else "the first phase"
        typer.echo(f"Revised Discovery: {superseded} earlier record(s) superseded; {first} reopened.")
        typer.echo(
            "Next: record what the user wants now (`goals assess pain`/`want`), then re-confirm "
            f"{first} with them"
            + (
                f". {', '.join(rereview)} can be re-reviewed only after {first} is accepted again."
                if rereview
                else "."
            )
        )

    _handle(run)


@assess_app.command("breakdown")
def assess_breakdown(
    breakdown_json: Optional[str] = typer.Argument(None),
    file: Optional[Path] = typer.Option(
        None, "--file", "-f", help="Read the breakdown JSON from a file."
    ),
    problem: Optional[str] = typer.Option(
        None, "--problem", help="Rephrased problem (switches to no-JSON flag mode)."
    ),
    subproblem: Optional[list[str]] = typer.Option(
        None,
        "--subproblem",
        help='Sub-problem, repeatable. Optional tasks/questions: '
        '"statement | task1; task2 | question1; question2".',
    ),
    why: Optional[list[str]] = typer.Option(
        None, "--why", help="A step in the 5-Whys chain. Repeat for the chain."
    ),
    pause: str = typer.Option("", "--pause", help="The Pause/satisficing check."),
    system: str = typer.Option("", "--system", help="System view (for recurring problems)."),
    phase: Optional[str] = typer.Option(None, "--phase", help="Phase this belongs to (e.g. P2)."),
    adds: Optional[list[str]] = typer.Option(
        None,
        "--adds",
        help="What a sub-problem's tasks add to existing answers; one per --subproblem, "
        "in the same order.",
    ),
) -> None:
    """Record how the agent broke a goal or phase into sub-problems.

    Two ways to author it:

    - Flag mode (no JSON): ``--problem "..." --subproblem "..." [--why ...]``.
      A sub-problem may carry tasks and open questions with a simple
      ``"statement | task1; task2 | q1; q2"`` form.
    - JSON mode: a full ProblemBreakdown object inline or via ``--file`` (for the
      richer fields like per-audience notes).

    This is the artifact behind the journey's "how the agent broke the problem down".
    """

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        if adds and len(adds) > len(subproblem or []):
            raise GoalsError(
                "Give at most one --adds per --subproblem, in the same order "
                '(in JSON mode, use each sub-problem\'s "adds" field).'
            )
        if problem is not None:
            if file is not None or breakdown_json is not None:
                raise GoalsError("Use flag mode (--problem) or JSON (--file/inline), not both.")
            subproblems = [_parse_subproblem(spec) for spec in (subproblem or [])]
            for part, added in zip(subproblems, adds or []):
                part.adds = added
            breakdown = ProblemBreakdown(
                problem=problem,
                phase_id=phase if phase is not None else snapshot.current_phase,
                whys=why or [],
                pause_note=pause,
                system_view=system,
                subproblems=subproblems,
            )
        else:
            if file is not None and breakdown_json is not None:
                raise GoalsError("Provide the breakdown as inline JSON or --file, not both.")
            if file is None and breakdown_json is None:
                raise GoalsError(
                    "Provide the breakdown in flag mode (--problem …) or as JSON (--file/inline)."
                )
            breakdown = _load_json_model(breakdown_json, file, ProblemBreakdown)
        append_event(
            Path.cwd(),
            Event(
                goal_id=snapshot.goal_id,
                event_type=EventType.BREAKDOWN_RECORDED,
                payload={"breakdown": breakdown.model_dump()},
            ),
        )
        typer.echo(f"Recorded breakdown: {breakdown.breakdown_id}")

    _handle(run)


@assess_app.command("journey")
def assess_journey(
    audience: str = typer.Option(
        "high_school", "--audience", help="high_school, college, or hobbyist."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Show the building journey in plain language at the chosen audience level."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        level = _validate_choice(
            audience, {"high_school", "college", "hobbyist"}, "audience"
        )
        if json_output:
            payload = {
                "assumptions": [a.model_dump() for a in snapshot.assumptions],
                "breakdowns": [b.model_dump() for b in snapshot.breakdowns],
                "judgements": [j.model_dump() for j in snapshot.judgements],
            }
            typer.echo(json.dumps(payload, indent=2))
        else:
            typer.echo(render_journey_text(snapshot, level))  # type: ignore[arg-type]

    _handle(run)


def _optional_snapshot(cwd: Path):
    try:
        return load_active_snapshot(cwd)
    except GoalsError:
        return None


def _phase_or_error(snapshot, phase_id: str) -> Phase:
    for phase in snapshot.phases:
        if phase.phase_id == phase_id:
            return phase
    valid = ", ".join(p.phase_id for p in snapshot.phases) or "none"
    raise GoalsError(f"Unknown phase id: {phase_id}. Valid phases: {valid}.")


def _checkpoint_or_none(phase: Phase, checkpoint_id: str) -> PhaseCheckpoint | None:
    for checkpoint in phase.checkpoints:
        if checkpoint.checkpoint_id == checkpoint_id:
            return checkpoint
    return None


def _validate_choice(value: str, choices: set[str], label: str) -> str:
    if value not in choices:
        raise GoalsError(f"{label} must be one of: {', '.join(sorted(choices))}")
    return value


def _user_area(value: str) -> str:
    return _validate_choice(
        value,
        {"risk", "communication", "workflow", "technical", "decision", "other"},
        "area",
    )


def _resolve_user_goal_id(goal: str) -> str:
    if goal != "current":
        return goal
    snapshot = _optional_snapshot(Path.cwd())
    return snapshot.goal_id if snapshot is not None else ""


def _personalization_or_none():
    try:
        return build_personalization_context()
    except GoalsError as exc:
        typer.echo(f"User memory warning: {exc}", err=True)
        return None


@phase_app.command("start")
def phase_start(phase_id: str) -> None:
    """Record that a phase has started."""

    def run():
        start_phase(Path.cwd(), phase_id)
        typer.echo(f"Started phase {phase_id}")

    _handle(run)


@phase_app.command("evidence")
def phase_evidence(
    phase_id: str,
    evidence_json: Optional[str] = typer.Argument(None),
    file: Optional[Path] = typer.Option(
        None, "--file", "-f", help="Read evidence JSON from a file."
    ),
) -> None:
    """Record phase evidence from a JSON object.

    Verifications only *declare* what will be checked. `ran`/`passed`/`exit_code`
    are engine-owned — they are set by `goals phase verify` (which runs the
    commands), so any values you put there are ignored.
    """

    def run():
        if file is not None and evidence_json is not None:
            raise GoalsError("Provide evidence as inline JSON or --file, not both.")
        if file is None and evidence_json is None:
            raise GoalsError("Provide evidence as inline JSON or --file.")
        evidence = _load_json_model(evidence_json, file, Evidence)
        # storage.py strips all of these engine-owned result fields on record.
        preset = sum(
            1
            for v in evidence.verifications
            if v.ran
            or v.passed
            or v.exit_code is not None
            or v.output_excerpt
            or v.ran_at
            or v.output_sha256
            or v.input_sha256
        )
        if preset:
            typer.echo(
                f"Note: ignored agent-set verification result fields "
                f"(ran/passed/exit_code/output_*) on {preset} verification(s) — "
                "run `goals phase verify` to record real results.",
                err=True,
            )
        record_phase_evidence(Path.cwd(), phase_id, evidence)
        typer.echo(f"Recorded evidence for {phase_id}")

    _handle(run)


@phase_app.command("verify")
def phase_verify(
    phase_id: str,
    inputs: Optional[list[str]] = typer.Option(
        None,
        "--input",
        help="A file every check reads, relative to the goal's folder (repeatable). "
        "If it changes later, the proof is stale.",
    ),
) -> None:
    """Run the phase's automated verifications and record real results.

    The engine runs each `auto` verification's command in the worktree and writes
    pass/fail from the actual exit code — the only path to a passing check. Run this
    after recording evidence and before `goals phase review`.
    """

    def run():
        report = verify_phase_workflow(Path.cwd(), phase_id, inputs or [])
        for r in report.results:
            mark = "PASS" if r["passed"] else "FAIL"
            why = "" if r["ran"] else f" ({r['output_excerpt']})"  # refused, or could not start
            if "refused" in r:
                earlier = "passed" if r["passed"] else "failed"
                mark = "NOT RUN"
                why = f" ({r['refused']}; not run again, so its earlier result stays: {earlier})"
            typer.echo(f"  [{mark}] {r['verification_id']}{why}")
        kept = sum("refused" in r for r in report.results)
        note = f" {kept} of them not run again, counted by the earlier result." if kept else ""
        typer.echo(
            f"Verified {phase_id}: {report.passed_count}/{len(report.results)} automated check(s) passed."
            + note
        )
        for verification_id, why in report.uncounted:
            typer.echo(
                f"  {_shown(verification_id)}: {_shown(why)}, so the review will not count this "
                "check."
            )
        if report.uncounted:
            typer.echo(
                "  Put each input in place and readable, or fix the check's `inputs` and record "
                f"the evidence again; then run `goals phase verify {_shown(phase_id)}` again."
            )
        if not report.passed:
            raise typer.Exit(1)

    _handle(run)


@phase_app.command("review")
def phase_review(phase_id: str) -> None:
    """Run the typed phase review gate."""

    def run():
        result = review_phase_workflow(Path.cwd(), phase_id)
        typer.echo(f"{result.verdict}: {result.summary}")
        for note in result.p2:
            typer.echo(f"  {note}")
        _echo_unverified_closes(phase_id)
        _echo_empty_checks(phase_id)
        if result.verdict != GateVerdict.PASS:
            if result.all_findings:
                for finding in result.all_findings:
                    typer.echo(f"  [{category_for(finding.fact_type)}] {finding.message}")
            else:
                for issue in result.p0:
                    typer.echo(f"  - {issue}")
            raise typer.Exit(1)

    _handle(run)


def _echo_unverified_closes(phase_id: str, snapshot: GoalSnapshot | None = None) -> None:
    """A passing gate never hides that the user's answer wasn't on record, nor, from any
    phase, that a rule was lifted on a terminal yes."""
    snapshot = snapshot or load_active_snapshot(Path.cwd())
    phase = next((p for p in snapshot.phases if p.phase_id == phase_id), None)
    lines = unverified_closes(phase) if phase is not None else []
    for other in snapshot.phases:
        if other is not phase:
            lines += unverified_closes(other, approvals_only=True)
    for line in lines:
        typer.echo(f"  {line}")


def _echo_empty_checks(phase_id: str, snapshot: GoalSnapshot | None = None) -> None:
    """Say so when a check can never fail. A watched run is warned, never blocked."""
    snapshot = snapshot or load_active_snapshot(Path.cwd())
    phase = next((p for p in snapshot.phases if p.phase_id == phase_id), None)
    if phase is None or phase.evidence is None:
        return
    for line in empty_check_warnings(empty_checks(phase.evidence.verifications)):
        typer.echo(f"  {line}")


@phase_app.command("accept")
def phase_accept(phase_id: str) -> None:
    """Accept a reviewed phase."""

    def run():
        report = accept_phase(Path.cwd(), phase_id)
        typer.echo(f"Accepted phase {phase_id}")
        _echo_unverified_closes(phase_id, report.snapshot)
        _echo_empty_checks(phase_id, report.snapshot)
        if report.warning:
            typer.echo(report.warning, err=True)
        if report.skipped_note:
            typer.echo(report.skipped_note)
        if report.completion_note:
            typer.echo(report.completion_note)
        if report.memory_digest:
            typer.echo(report.memory_digest)
        if report.interview:
            typer.echo(report.interview)

    _handle(run)


@skills_app.command("list")
def skills_list(
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """List skills discovered in agent skill dirs and bundled Goals skills."""

    def run():
        skills = list_skills_workflow()
        if json_output:
            typer.echo(json.dumps([skill.model_dump() for skill in skills], indent=2))
        else:
            typer.echo(render_skills_list(skills))

    _handle(run)


@skills_app.command("install")
def skills_install(
    target: str = typer.Option(
        ...,
        "--target",
        help="Where to install goals' bundled skills: claude, codex, or both.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing differing same-named skill (replaces your version).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Optionally install goals' bundled skills into an agent's skill dir."""

    def run():
        choice = _validate_choice(target, {"claude", "codex", "both"}, "target")
        targets = ["claude", "codex"] if choice == "both" else [choice]
        report = install_skills_workflow(targets, force=force)
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_install_report(report))

    _handle(run)


@skills_app.command("preflight")
def skills_preflight(
    objective: Optional[str] = typer.Argument(
        None, help="Objective to classify. Defaults to the active goal objective."
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Exit non-zero when required capabilities are missing."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Infer needed capabilities and surface missing or unavailable skills."""

    def run():
        target = objective
        if target is None:
            target = load_active_snapshot(Path.cwd()).objective
        report = preflight_skills(target)
        if json_output:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(render_skill_capability_report(report))
        if strict and not report.passed:
            raise typer.Exit(1)

    _handle(run)


@skills_app.command("import")
def skills_import(
    source: Path = typer.Argument(..., help="Directory containing a SKILL.md to quarantine."),
    name: str = typer.Option("", "--name", help="Quarantine name; defaults to the source dir name."),
) -> None:
    """Copy an external skill into quarantine for review, not execution."""

    def run():
        target = import_skill(source, name)
        typer.echo(f"Quarantined skill for review: {target}")
        typer.echo("Review provenance and contents before promoting it into an agent skill dir.")

    _handle(run)


def _default_loop_out(out: Optional[Path]) -> Path:
    return out.expanduser() if out is not None else Path.cwd() / ".goals"


def _parse_loop_answers(items: list[str] | None) -> dict[str, str]:
    answers: dict[str, str] = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise GoalsError("--answer must be KEY=value, for example --answer N=5.")
        answers[key.strip()] = value.strip()
    return answers


def _loop_artifacts(out_dir: Path) -> list[Path]:
    names = ("loop-design.json", "goal-state.json", "GOAL.md", "loop.html")
    return [out_dir / name for name in names if (out_dir / name).exists()]


@loop_app.command("build")
def loop_build(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Directory to save the loop into (default: ./.goals)."
    ),
    script: Optional[Path] = typer.Option(
        None, "--script", help="Run builder commands from a file instead of prompting."
    ),
    append: bool = typer.Option(
        False,
        "--append",
        help="When replaying --script, append to an existing design instead of rebuilding from empty.",
    ),
) -> None:
    """Interactively compose a goal loop (or replay a command script)."""

    def run():
        out_dir = _default_loop_out(out)
        session = new_session(out_dir)
        design_file = out_dir / "loop-design.json"
        if design_file.exists() and (script is None or append):
            session.design = load_design(design_file)
            typer.echo(f"Loaded existing design from {design_file}")
        elif design_file.exists() and script is not None:
            typer.echo(f"Rebuilding from empty design; use --append to extend {design_file}")
        if script is not None:
            if not script.exists():
                raise GoalsError(f"Script not found: {script}")
            commands = script.read_text(encoding="utf-8").splitlines()
            run_script(session, commands, write=typer.echo)
        else:
            run_builder(session, write=typer.echo)

    _handle(run)


@loop_app.command("import")
def loop_import(
    source: str = typer.Argument(
        ...,
        help="Loop source: URL, local file, directory, builder script, catalog JSON/YAML, or '-'.",
    ),
    out: Optional[Path] = typer.Option(
        None, "--out", help="Directory to save the loop into (default: ./.goals)."
    ),
    select: str = typer.Option(
        "",
        "--select",
        help="Loop id/slug/title when the source contains more than one loop.",
    ),
    answer: Optional[list[str]] = typer.Option(
        None,
        "--answer",
        help="Answer an import placeholder as KEY=value. Repeat for multiple answers.",
    ),
    no_prompt: bool = typer.Option(
        False,
        "--no-prompt",
        help="Do not ask questions; fail if --select or --answer is required.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite existing loop artifacts in --out.",
    ),
) -> None:
    """Import an external loop definition into Goals loop-design artifacts."""

    def run():
        out_dir = _default_loop_out(out)
        profile_root = profile_root_for_loop_path(out_dir, cwd=Path.cwd())
        existing = _loop_artifacts(out_dir)
        if existing and not force:
            found = ", ".join(str(path) for path in existing)
            raise GoalsError(
                "Refusing to overwrite existing loop artifacts. "
                f"Use --force to replace: {found}"
            )
        interactive = sys.stdin.isatty() and not no_prompt

        def ask_selection(candidates):
            typer.echo("Source contains multiple loops:")
            for index, candidate in enumerate(candidates, start=1):
                typer.echo(f"{index}. {candidate.candidate_id} — {candidate.title}")
            choice = typer.prompt("Import which loop? Enter number, slug, or title")
            if choice.isdigit():
                index = int(choice)
                if 1 <= index <= len(candidates):
                    return candidates[index - 1].candidate_id
            return choice

        def ask_question(question):
            if question.default:
                return typer.prompt(question.prompt, default=question.default)
            return typer.prompt(question.prompt)

        result = import_loop_design(
            source,
            select=select,
            answers=_parse_loop_answers(answer),
            ask_selection=ask_selection if interactive else None,
            ask_question=ask_question if interactive else None,
            root=Path.cwd(),
        )
        saved = save_design(result.design, out_dir, profile_root=profile_root)
        typer.echo(render_import_result(result, design_path=saved.design_path))

    _handle(run)


@loop_app.command("activate")
def loop_activate(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Directory holding loop-design.json (default: ./.goals)."
    ),
    agent: ModeAAdapter = typer.Option(
        "auto",
        "--agent",
        "--adapter",
        help="Native agent to prepare instructions for.",
    ),
    autonomy: str = typer.Option("standard", help="careful, standard, fast, or swarm"),
    worktree: bool = typer.Option(False, "--worktree", help="Force an isolated worktree."),
    in_place: bool = typer.Option(False, "--in-place", help="Work on the current branch."),
) -> None:
    """Start an executable goal from a saved loop design."""

    def run():
        if worktree and in_place:
            raise GoalsError("Choose either --worktree or --in-place, not both.")
        requested = "worktree" if worktree else "in_place" if in_place else "auto"
        loop_dir = _default_loop_out(out)
        profile_root = profile_root_for_loop_path(loop_dir, cwd=Path.cwd())
        report = start_workflow(
            "",
            Path.cwd(),
            agent=agent,
            autonomy=autonomy,
            workspace=requested,
            loop=loop_dir,
            profile_root=profile_root,
        )
        typer.echo(render_start_workflow(report))

    _handle(run)


@loop_app.command("export")
def loop_export(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Directory holding loop-design.json (default: ./.goals)."
    ),
    html_only: bool = typer.Option(
        False, "--html-only", help="Only re-render the HTML, not the portable spec."
    ),
) -> None:
    """Re-render a saved loop design to HTML (and the portable spec)."""

    def run():
        out_dir = _default_loop_out(out)
        profile_root = profile_root_for_loop_path(out_dir, cwd=Path.cwd())
        design = load_design(out_dir)
        if html_only:
            html_path = out_dir / "loop.html"
            atomic_write_text(html_path, render_loop_html(design, profile_root=profile_root))
            typer.echo(f"Wrote {html_path}")
        else:
            result = save_design(design, out_dir, profile_root=profile_root)
            typer.echo(f"Wrote {result.html_path}, {result.state_path}, {result.markdown_path}")

    _handle(run)


@loop_app.command("check")
def loop_check(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Directory holding loop-design.json (default: ./.goals)."
    ),
    fix: bool = typer.Option(
        False, "--fix", help="Apply safe, reversible fixes and re-save the design."
    ),
    target_agent: Optional[str] = typer.Option(
        None,
        "--target-agent",
        help="Require referenced skills to be installed for claude or codex.",
    ),
) -> None:
    """Lint a designed loop for issues (and optionally auto-fix the safe ones)."""

    def run():
        out_dir = _default_loop_out(out)
        profile_root = profile_root_for_loop_path(out_dir, cwd=Path.cwd())
        design = load_design(out_dir)
        target = (
            cast(AgentName, _validate_choice(target_agent, {"claude", "codex"}, "target-agent"))
            if target_agent is not None
            else None
        )
        if fix:
            fixed, changes = apply_fixes(design, target_agent=target, profile_root=profile_root)
            if changes:
                save_design(fixed, out_dir, profile_root=profile_root)
            typer.echo(render_fix_summary(changes))
            design = fixed
        report = check_loop(design, target_agent=target, profile_root=profile_root)
        typer.echo(render_loop_check_report(report))
        if report.has_blocking:
            raise typer.Exit(1)

    _handle(run)


@loop_app.command("detect")
def loop_detect(phase_id: str) -> None:
    """Detect and log regressions for a phase (run after it is accepted)."""

    def run():
        snapshot = load_active_snapshot(Path.cwd())
        report = log_phase_regression(Path.cwd(), snapshot, phase_id)
        typer.echo(render_regression_report(report))

    _handle(run)


@loop_app.command("improve")
def loop_improve(
    apply: bool = typer.Option(
        False, "--apply", help="Apply the safe, reversible loop-design fixes (approval)."
    ),
    out: Optional[Path] = typer.Option(
        None, "--out", help="Directory holding loop-design.json (default: ./.goals)."
    ),
) -> None:
    """Turn accumulated, evidence-backed memory into a reviewable change set."""

    def run():
        # Snapshot is optional: the design-first flow (a saved loop, no active
        # goal yet) can still surface and apply the safe loop-design fixes.
        snapshot = _optional_snapshot(Path.cwd())
        design_dir = _default_loop_out(out)
        if not (design_dir / "loop-design.json").exists():
            design_dir = None
        if snapshot is None and design_dir is None:
            raise GoalsError(
                "Nothing to improve: no active goal and no loop-design.json found. "
                "Run `goals loop build` or `goals start` first."
            )
        if apply:
            plan = apply_loop_improvements(Path.cwd(), snapshot, design_dir=design_dir)
        else:
            plan = plan_loop_improvements(Path.cwd(), snapshot, design_dir=design_dir)
        typer.echo(render_loop_improvement_plan(plan))

    _handle(run)


@hooks_app.command("session-start")
def hooks_session_start() -> None:
    """Emit the SessionStart payload (active goal context) for the plugin hook."""
    typer.echo(session_start_payload(Path.cwd()), nl=False)


@hooks_app.command("stop")
def hooks_stop() -> None:
    """Emit the Stop payload: the opt-in phase gate (GOALS_ENFORCE) and the budget warning."""
    payload = _hook_stdin_payload()
    transcript_path = payload.get("transcript_path")
    session_id = payload.get("session_id")
    typer.echo(
        stop_payload(
            Path.cwd(),
            transcript_path=transcript_path if isinstance(transcript_path, str) else None,
            session_id=session_id if isinstance(session_id, str) else "",
        ),
        nl=False,
    )


@hooks_app.command("user-prompt", hidden=True)
def hooks_user_prompt() -> None:
    """Backend for the host's UserPromptSubmit hook — not for agents to call.

    Records the user's typed message in the goal waiting on them. Silent and
    fail-open: it never prints (stdout would be injected into the conversation)
    and never blocks the prompt. Only a payload shaped like the host's
    UserPromptSubmit event is recorded.
    """
    try:
        payload = _hook_stdin_payload()
        prompt = payload.get("prompt")
        cwd = payload.get("cwd")
        session_id = payload.get("session_id")
        if payload.get("hook_event_name") != "UserPromptSubmit" or not isinstance(prompt, str):
            return
        record_user_prompt(
            Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd(),
            prompt,
            session_id=session_id if isinstance(session_id, str) else "",
        )
    except Exception:  # noqa: BLE001 - a hook must never break the user's prompt
        return


def _hook_stdin_payload() -> dict:
    """Read the hook's JSON stdin payload, fail-open.

    Claude Code pipes hooks a JSON object (``prompt``, ``cwd``, ``transcript_path``
    and friends). Anything unexpected — no stdin, a tty, blank input, malformed
    JSON, a non-object — degrades to ``{}`` so a hook never crashes the session
    over its own input.
    """
    try:
        if sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001 - a hook must not crash on stdin
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


@app.command(rich_help_panel="Portability")
def setup(
    agent: str = typer.Option(..., "--agent", help="Wire up: claude, codex, or both."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without applying."),
) -> None:
    """One command to make goals work inside Claude Code and/or Codex."""

    def run():
        choice = _validate_choice(agent, {"claude", "codex", "both"}, "agent")
        targets = ["claude", "codex"] if choice == "both" else [choice]
        report = setup_agents(targets, dry_run=dry_run)
        typer.echo(render_setup_report(report))

    _handle(run)


@app.command(rich_help_panel="Simple workflow")
def diagram(
    source: str = typer.Option(
        "architecture", "--source", help="What to diagram: architecture or loop."
    ),
    fmt: str = typer.Option("mermaid", "--format", help="Output format: mermaid or excalidraw."),
    out: Optional[Path] = typer.Option(
        None, "--out", help="Write to a file instead of stdout."
    ),
) -> None:
    """Generate a clean diagram of the goal architecture or designed loop."""

    def run():
        src = _validate_choice(source, {"architecture", "loop"}, "source")
        fmt_choice = _validate_choice(fmt, {"mermaid", "excalidraw"}, "format")
        if src == "architecture":
            snapshot = load_active_snapshot(Path.cwd())
            content = render_architecture_diagram(
                architecture_for_snapshot(snapshot), fmt=fmt_choice
            )
        else:
            design = load_design(Path.cwd() / ".goals")
            content = render_loop_diagram(design, fmt=fmt_choice)
        if out is not None:
            atomic_write_text(out, content)
            typer.echo(f"Wrote {out}")
        else:
            typer.echo(content)

    _handle(run)


if __name__ == "__main__":
    app()
