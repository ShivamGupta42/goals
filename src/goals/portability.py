"""Portable, vendor-neutral goal artifacts.

This is the part of Goals that stays valuable even as Claude Code and Codex
evolve their own native loops. It turns the internal goal snapshot into:

1. A committable portable spec (`.goals/goal-state.json` + `.goals/GOAL.md`)
   that any agent can read to resume the task. The "AGENTS.md for task state".
2. A managed context block synced into `AGENTS.md` and `CLAUDE.md`, so a team
   using both Claude Code and Codex never drifts.
3. A native stop-condition emitted from the current phase's acceptance criteria,
   ready to paste into Claude Code's `/goal` or Codex's task definition.

Unlike `.agent-workflow/` (local run state, git-ignored, may contain machine
paths), everything here is meant to be committed. Raw check output is left out (its
``output_sha256`` stays). The goal's folder, the base repo and the home folder are
replaced in check commands, rationales, ``checks_run``, artifact paths and errors,
and tool-health details and fallbacks. All other text, commands included, is
exported as recorded, so a secret typed into a command or a note is exported.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from goals.criteria import criterion_refs
from goals.models import (
    PORTABLE_SPEC_VERSION,
    ContextSyncResult,
    GoalSnapshot,
    NativeGoalEmission,
    Phase,
    PortableExport,
    Verification,
    WorktreeLease,
)
from goals.storage import atomic_write_text

NativeAdapter = Literal["claude", "codex"]

CONTEXT_START = "<!-- goals:context:start -->"
CONTEXT_END = "<!-- goals:context:end -->"
_BLOCK_RE = re.compile(
    re.escape(CONTEXT_START) + r".*?" + re.escape(CONTEXT_END), re.DOTALL
)

#: Claude Code's `/goal` condition has a ~4000-char limit. Stay under it.
CLAUDE_GOAL_MAX = 4000

#: Files the context block is synced into, in priority order. AGENTS.md is the
#: cross-vendor standard (read by Codex, Cursor, Aider, Gemini, ...); CLAUDE.md
#: is Claude Code's native memory file.
CONTEXT_TARGETS: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")


# --------------------------------------------------------------------------- #
# 1. Portable goal-state spec
# --------------------------------------------------------------------------- #
def build_portable_state(snapshot: GoalSnapshot) -> dict:
    """Build the vendor-neutral goal-state dict (see the module docstring)."""
    return {
        "spec_version": PORTABLE_SPEC_VERSION,
        "goal_id": snapshot.goal_id,
        "objective": snapshot.objective,
        "why": snapshot.why,
        "status": str(snapshot.status),
        "autonomy": snapshot.autonomy,
        "branch": snapshot.topology.branch,
        "current_phase": snapshot.current_phase,
        "definition_of_done": list(snapshot.definition_of_done),
        "phases": [_portable_phase(phase, snapshot.topology) for phase in snapshot.phases],
        "open_decisions": [
            {
                "id": decision.decision_id,
                "title": decision.title,
                "priority": decision.priority,
                "recommendation": decision.recommendation,
                "options": [option.label for option in decision.options],
            }
            for decision in snapshot.decisions
            if decision.priority == "blocking"
        ],
        "blockers": list(snapshot.blockers),
        "risks": list(snapshot.risks),
        "learnings": list(snapshot.learnings),
        "tool_health": [
            {
                **check.model_dump(mode="json"),
                "detail": _without_local_paths(check.detail, snapshot.topology),
                "fallback": _without_local_paths(check.fallback, snapshot.topology),
            }
            for check in snapshot.tool_health
        ],
        "assumptions": [
            {
                "id": assumption.assumption_id,
                "statement": assumption.statement,
                "building": assumption.building,
                "toward": assumption.toward,
                "depends_on": assumption.depends_on,
                "status": assumption.status,
                "phase": assumption.phase_id,
            }
            for assumption in snapshot.assumptions
        ],
        "breakdowns": [
            {
                "id": breakdown.breakdown_id,
                "phase": breakdown.phase_id,
                "problem": breakdown.problem,
                "whys": list(breakdown.whys),
                "pause_note": breakdown.pause_note,
                "system_view": breakdown.system_view,
                "subproblems": [
                    {
                        "statement": sub.statement,
                        "solves": sub.solves,
                        "tasks": list(sub.tasks),
                        "open_questions": list(sub.open_questions),
                    }
                    for sub in breakdown.subproblems
                ],
            }
            for breakdown in snapshot.breakdowns
        ],
        "last_updated": snapshot.last_updated,
    }


def _portable_phase(phase: Phase, topology: WorktreeLease) -> dict:
    evidence = None
    if phase.evidence is not None:
        evidence = {
            "acceptance_met": list(phase.evidence.acceptance_met),
            "acceptance_not_met": list(phase.evidence.acceptance_not_met),
            "checks_run": [
                _without_local_paths(check, topology) for check in phase.evidence.checks_run
            ],
            "verifications": [
                _portable_verification(verification, topology)
                for verification in phase.evidence.verifications
            ],
            "known_gaps": list(phase.evidence.known_gaps),
            "confidence": phase.evidence.confidence,
        }
        if phase.evidence.artifacts:
            evidence["artifacts"] = [
                {
                    "path": _without_local_paths(artifact.path, topology),
                    "sha256": artifact.sha256,
                    "size_bytes": artifact.size_bytes,
                    "missing": artifact.missing,
                    "error": _without_local_paths(artifact.error, topology),
                }
                for artifact in phase.evidence.artifacts
            ]
    return {
        "phase_id": phase.phase_id,
        "title": phase.title,
        "goal": phase.goal,
        "status": str(phase.status),
        "acceptance_criteria": [
            {"id": ref.criterion_id, "text": ref.text}
            for ref in criterion_refs(phase)
        ],
        "protocol": phase.protocol.model_dump(mode="json"),
        "evidence": evidence,
    }


def _portable_verification(verification: Verification, topology: WorktreeLease) -> dict:
    # Raw output can hold tokens or private file contents; it stays in `.agent-workflow/`.
    data = verification.model_dump(mode="json", exclude={"output_excerpt"})
    for field in ("command", "rationale"):
        data[field] = _without_local_paths(data[field], topology)
    return data


def _without_local_paths(text: str, topology: WorktreeLease) -> str:
    """Replace the goal's worktree, its base repo and the home folder with stand-ins."""
    stand_ins = [
        (topology.worktree_path, "."),
        (topology.base_repo, "<base-repo>"),
        (str(Path.home()), "~"),
    ]
    # Longest first, so a folder inside another one is matched whole.
    for path, stand_in in sorted(stand_ins, key=lambda pair: len(pair[0]), reverse=True):
        # "/" and the "." a loop design uses as a placeholder are not local paths.
        if not Path(path).is_absolute() or Path(path).parent == Path(path):
            continue
        # The lookahead keeps a sibling such as `<path>-old` from matching.
        text = re.sub(re.escape(path) + r"(?![\w-]|\.\w)", lambda _: stand_in, text)
    return text


def render_goal_markdown(snapshot: GoalSnapshot) -> str:
    """Render the human- and agent-readable GOAL.md."""
    lines = [
        f"# Goal: {snapshot.objective}",
        "",
        "> Portable goal state generated by Goals "
        f"(spec v{PORTABLE_SPEC_VERSION}), meant to be committed. Any agent — Claude",
        "> Code, Codex, Cursor, Aider — can read this file (and "
        "`.goals/goal-state.json`)",
        "> to resume the task without losing the thread.",
        "> Raw check output is left out and the goal, base repo and home folders are replaced in",
        "> check and tool fields. Other text is as written, so a typed secret would be exported.",
        "",
        f"- **Status:** {snapshot.status}",
        f"- **Current phase:** {snapshot.current_phase or 'none'}",
        f"- **Branch:** `{snapshot.topology.branch}`",
    ]
    if snapshot.why:
        lines.append(f"- **Why:** {snapshot.why}")
    lines += ["", "## Definition of Done", *_bullets(snapshot.definition_of_done), ""]

    lines.append("## Phases")
    for phase in snapshot.phases:
        marker = "→ " if phase.phase_id == snapshot.current_phase else ""
        lines += ["", f"### {marker}{phase.phase_id} — {phase.title}  [{phase.status}]"]
        if phase.goal:
            lines.append(f"Goal: {phase.goal}")
        if phase.acceptance_criteria:
            lines.append("")
            met = set(phase.evidence.acceptance_met) if phase.evidence else set()
            for ref in criterion_refs(phase):
                box = "x" if ref.text in met or ref.criterion_id in met else " "
                lines.append(f"- [{box}] `{ref.criterion_id}` {ref.text}")
        if phase.protocol.skills:
            lines.append("")
            lines.append("Required skills:")
            lines.extend(_bullets(phase.protocol.skills))
        if phase.protocol.validation_profiles:
            lines.append("")
            lines.append("Validation profiles:")
            lines.extend(_bullets(phase.protocol.validation_profiles))
        if phase.protocol.termination_conditions:
            lines.append("")
            lines.append("Termination conditions:")
            lines.extend(_bullets(phase.protocol.termination_conditions))
        if phase.evidence is not None:
            lines.append(
                f"- _Evidence: {len(phase.evidence.checks_run)} check(s) run, "
                f"confidence {phase.evidence.confidence:.1f}._"
            )

    blocking = [d for d in snapshot.decisions if d.priority == "blocking"]
    if blocking:
        lines += ["", "## Open Decisions (need the user)"]
        for decision in blocking:
            options = ", ".join(option.label for option in decision.options)
            lines.append(f"- **{decision.title}** — recommend: {decision.recommendation}")
            if options:
                lines.append(f"  - Options: {options}")

    if snapshot.assumptions:
        lines += ["", "## Building journey — what the agent assumed"]
        for assumption in snapshot.assumptions:
            flag = " _(load-bearing)_" if assumption.depends_on else ""
            toward = f" — toward {assumption.toward}" if assumption.toward else ""
            lines.append(f"- [{assumption.status}]{flag} {assumption.statement}{toward}")

    known_gaps = _known_gaps(snapshot)
    if known_gaps:
        lines += ["", "## Known gaps", *_bullets(known_gaps)]
    open_questions = _open_questions(snapshot)
    if open_questions:
        lines += ["", "## Open questions", *_bullets(open_questions)]

    for title, items in (
        ("Blockers", snapshot.blockers),
        ("Risks", snapshot.risks),
        ("Learnings", snapshot.learnings),
    ):
        if items:
            lines += ["", f"## {title}", *_bullets(items)]

    lines += [
        "",
        "## Machine-readable",
        f"See `.goals/goal-state.json` (portable spec v{PORTABLE_SPEC_VERSION}).",
        "",
    ]
    return "\n".join(lines)


def _known_gaps(snapshot: GoalSnapshot) -> list[str]:
    """Gaps phases recorded in their evidence, each once, tagged with its phase."""
    gaps: list[str] = []
    seen: set[str] = set()
    for phase in snapshot.phases:
        if phase.evidence is None:
            continue
        for gap in phase.evidence.known_gaps:
            text = " ".join(gap.split())
            if text and text not in seen:
                seen.add(text)
                gaps.append(f"{phase.phase_id}: {text}")
    return gaps


def _open_questions(snapshot: GoalSnapshot) -> list[str]:
    """Questions the agent left open while breaking the problem down.

    Breakdowns a Discovery revision replaced belong to the old framing, so their
    questions are left out (the same rule as DISCOVERY.md).
    """
    latest = snapshot.discovery_revisions[-1] if snapshot.discovery_revisions else None
    replaced = set(latest.earlier_breakdowns) if latest else set()
    questions = (
        " ".join(question.split())
        for breakdown in snapshot.breakdowns
        if breakdown.breakdown_id not in replaced
        for sub in breakdown.subproblems
        for question in sub.open_questions
    )
    return list(dict.fromkeys(question for question in questions if question))


def export_snapshot(snapshot: GoalSnapshot) -> PortableExport:
    """Write the portable spec pair for an already-derived snapshot."""
    worktree = Path(snapshot.topology.worktree_path)
    goals_dir = worktree / ".goals"
    state_path = goals_dir / "goal-state.json"
    markdown_path = goals_dir / "GOAL.md"
    payload = json.dumps(build_portable_state(snapshot), indent=2, ensure_ascii=False)
    atomic_write_text(state_path, payload + "\n")
    atomic_write_text(markdown_path, render_goal_markdown(snapshot))
    return PortableExport(
        spec_version=PORTABLE_SPEC_VERSION,
        goal_id=snapshot.goal_id,
        state_path=str(state_path),
        markdown_path=str(markdown_path),
        phase_count=len(snapshot.phases),
    )


def export_goal(cwd: Path) -> PortableExport:
    """Write the portable spec pair into `<worktree>/.goals/`."""
    return export_snapshot(load_active_snapshot(cwd))


# --------------------------------------------------------------------------- #
# 2. Context file converter / sync (AGENTS.md <-> CLAUDE.md)
# --------------------------------------------------------------------------- #
def render_context_block(snapshot: GoalSnapshot) -> str:
    """Render the managed block injected into AGENTS.md / CLAUDE.md."""
    current = _current_phase_or_none(snapshot)
    phase_line = (
        f"{current.phase_id} — {current.title}" if current is not None else "none"
    )
    lines = [
        CONTEXT_START,
        "## Active Goal (managed by Goals — do not edit between these markers)",
        "",
        f"**Objective:** {snapshot.objective}",
        f"**Current phase:** {phase_line}",
    ]
    if snapshot.definition_of_done:
        lines += ["", "**Definition of done:**", *_bullets(snapshot.definition_of_done)]
    if current is not None and current.acceptance_criteria:
        lines += [
            "",
            f"**Acceptance criteria for {current.phase_id}:**",
            *_bullets(current.acceptance_criteria),
        ]
    lines += [
        "",
        "**Working agreement:** Read `.goals/GOAL.md` for full phase, acceptance, "
        "and evidence state, and `.goals/goal-state.json` for the machine-readable "
        "spec. Work only on the current phase, record evidence, and run "
        "`goals check` before review.",
        CONTEXT_END,
    ]
    return "\n".join(lines)


def sync_context_files(
    cwd: Path, *, targets: tuple[str, ...] = CONTEXT_TARGETS
) -> ContextSyncResult:
    """Idempotently sync the managed goal block into context files.

    Human-authored content outside the markers is always preserved. Files are
    created if missing, the block is replaced in place if present, or appended
    if the file exists without markers.
    """
    snapshot = load_active_snapshot(cwd)
    worktree = Path(snapshot.topology.worktree_path)
    block = render_context_block(snapshot)
    result = ContextSyncResult()
    for name in targets:
        path = worktree / name
        if not path.exists():
            atomic_write_text(path, _new_context_file(name, block))
            result.created.append(name)
            continue
        existing = path.read_text(encoding="utf-8")
        updated = _replace_block(existing, block)
        if updated == existing:
            result.unchanged.append(name)
        else:
            atomic_write_text(path, updated)
            result.updated.append(name)
    return result


def _new_context_file(name: str, block: str) -> str:
    heading = name.removesuffix(".md").replace("_", " ").title()
    return f"# {heading}\n\n{block}\n"


def _replace_block(existing: str, block: str) -> str:
    if CONTEXT_START not in existing or CONTEXT_END not in existing:
        return existing.rstrip() + "\n\n" + block + "\n"
    # Replace the first managed block in place and drop any duplicates left by
    # earlier runs or hand edits, so the file always ends up with exactly one.
    replaced = False

    def _sub(_match: re.Match[str]) -> str:
        nonlocal replaced
        if replaced:
            return ""
        replaced = True
        return block

    result = _BLOCK_RE.sub(_sub, existing)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.rstrip() + "\n"


# --------------------------------------------------------------------------- #
# 3. Native stop-condition emitter
# --------------------------------------------------------------------------- #
def build_native_goal_emission(
    snapshot: GoalSnapshot, adapter: NativeAdapter
) -> NativeGoalEmission:
    """Derive a transcript-verifiable native stop-condition from acceptance."""
    current = _current_phase_or_none(snapshot)
    criteria = current.acceptance_criteria if current is not None else []
    phase_id = current.phase_id if current is not None else "the current phase"
    criteria_text = "; ".join(criteria) if criteria else "the phase definition of done"
    condition = (
        f"Every acceptance criterion for Goals phase {phase_id} is satisfied "
        f"({criteria_text}), `goals check` reports `Overall: pass` with nothing "
        f"under `Needs The User`, and `goals phase accept {phase_id}` has run "
        "successfully."
    )
    if adapter == "claude":
        # Typed into Claude Code's prompt (a slash command), not a shell — the
        # backticks in `condition` are literal markdown here. Keep it under the
        # `/goal` length limit: if the inline criteria blow past it, point at
        # the durable spec instead of pasting every criterion.
        if len(f"/goal {condition}") > CLAUDE_GOAL_MAX:
            condition = (
                f"Every acceptance criterion for Goals phase {phase_id} (listed "
                "in `.goals/GOAL.md`) is satisfied, `goals check` reports "
                "`Overall: pass` with nothing under `Needs The User`, and "
                f"`goals phase accept {phase_id}` has run successfully."
            )
        command = f"/goal {condition}"
        notes = [
            "Paste the line into Claude Code with the `/goal` command; its Stop "
            "hook keeps the session working until the condition holds.",
            "The native `/goal` check reads only the transcript — keep the durable "
            "proof in `.goals/goal-state.json` via `goals phase evidence`.",
            "For deterministic enforcement, set GOALS_ENFORCE=1: the Goals Stop "
            "hook reads durable gate state (not the transcript) and circuit "
            "breakers hand control back to you instead of looping forever — a "
            "review-attempt cap (GOALS_MAX_PHASE_ATTEMPTS, default 3) and an "
            "opt-in token budget (GOALS_MAX_TOKENS).",
        ]
    else:
        # Pasted into Codex as the task's definition of done — NOT a shell
        # command. Never wrap in `codex "..."`: the condition contains backticks
        # that a shell would execute as command substitution (e.g. running
        # `goals phase accept`) the moment it is pasted into a terminal.
        command = condition
        notes = [
            "Paste this as the task's definition of done in Codex; it is task "
            "text, not a shell command.",
            "If the local Codex goal feature is unavailable, paste it into the "
            "current session and let Goals remain the state layer.",
        ]
    return NativeGoalEmission(
        adapter=adapter, condition=condition, command=command, notes=notes
    )


def emit_native_goal(cwd: Path, adapter: NativeAdapter) -> NativeGoalEmission:
    return build_native_goal_emission(load_active_snapshot(cwd), adapter)


def render_native_goal_emission(emission: NativeGoalEmission) -> str:
    if emission.adapter == "claude":
        label = "Paste into Claude Code (a `/goal` prompt line, not a shell command):"
    else:
        label = "Paste into Codex as the task's definition of done (task text, not a shell command):"
    lines = [
        f"# Native goal condition ({emission.adapter})",
        "",
        label,
        "",
        f"    {emission.command}",
        "",
        "Notes:",
        *_bullets(emission.notes),
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _current_phase_or_none(snapshot: GoalSnapshot) -> Phase | None:
    if snapshot.current_phase is None:
        return None
    for phase in snapshot.phases:
        if phase.phase_id == snapshot.current_phase:
            return phase
    return None


def load_active_snapshot(cwd: Path) -> GoalSnapshot:
    from goals.runtime import load_active_snapshot as _load_active_snapshot

    return _load_active_snapshot(cwd)


def _bullets(items: list[str]) -> list[str]:
    if not items:
        return ["- None recorded."]
    return [f"- {item}" for item in items]


def render_export(export: PortableExport) -> str:
    return "\n".join(
        [
            "# Portable Goal Export",
            "",
            f"Spec version: {export.spec_version}",
            f"Goal id: {export.goal_id}",
            f"Phases: {export.phase_count}",
            f"State: `{export.state_path}`",
            f"Markdown: `{export.markdown_path}`",
            "",
            "Commit these files so any agent can resume the goal. Raw check output is "
            "left out and the goal, base repo and home folders are replaced in check and "
            "tool fields; commands, notes and other text are written as recorded, so a "
            "secret typed into one would be exported.",
        ]
    ) + "\n"


def render_context_sync(result: ContextSyncResult) -> str:
    def line(label: str, names: list[str]) -> str:
        return f"- {label}: {', '.join(names) if names else 'none'}"

    return "\n".join(
        [
            "# Context Sync",
            "",
            line("Created", result.created),
            line("Updated", result.updated),
            line("Unchanged", result.unchanged),
            "",
            "Human-authored content outside the `goals:context` markers is "
            "preserved.",
        ]
    ) + "\n"
