import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals.architecture import (
    analyze_code_architecture,
    architecture_for_snapshot,
    build_architecture_brief,
    render_architecture_check_report,
    render_architecture_markdown,
    render_architecture_brief,
    render_mermaid,
)
from goals.cli import app
from goals.models import (
    ArchitectureNode,
    Evidence,
    GoalArchitectureMap,
    GoalSnapshot,
    PhaseStatus,
    WorktreeLease,
)
from goals.runtime import create_goal, default_phases, load_active_snapshot

runner = CliRunner()


def test_architecture_defaults_to_phase_map(tmp_path: Path) -> None:
    phases = default_phases("Ship a dashboard")
    phases[0].evidence = Evidence(
        changed_files=["src/goals/dashboard.py"],
        checks_run=["uv run pytest -q"],
        acceptance_met=["dashboard renders"],
        confidence=0.9,
        notes="Dashboard updated.",
    )
    phases[0].status = PhaseStatus.ACCEPTED
    phases[1].status = PhaseStatus.IN_PROGRESS
    snapshot = GoalSnapshot(
        goal_id="demo",
        objective="Ship a dashboard",
        topology=WorktreeLease(
            base_repo=str(tmp_path),
            base_branch="main",
            worktree_path=str(tmp_path),
            branch="goal/demo",
        ),
        phases=phases,
        current_phase="P2",
    )

    architecture = architecture_for_snapshot(snapshot)
    output = tmp_path / "architecture.md"
    render_architecture_markdown(architecture, output)
    text = output.read_text()

    assert architecture.nodes[0].status == "built"
    assert "src/goals/dashboard.py" in architecture.nodes[0].evidence_refs
    assert "```mermaid" in text
    assert "Architecture Brief" in text
    assert "Verify evidence" in text
    assert "Confirm outcome and plan" in text


def test_architecture_brief_surfaces_review_focus_and_evidence_gaps() -> None:
    architecture = GoalArchitectureMap(
        title="Demo architecture",
        overview="A dashboard backed by event state.",
        nodes=[
            ArchitectureNode(
                node_id="state",
                label="Goal state",
                plain_summary="Stores events.",
                status="built",
                evidence_refs=["events.jsonl", "pytest"],
            ),
            ArchitectureNode(
                node_id="dashboard",
                label="Dashboard",
                plain_summary="Shows progress.",
                status="built",
            ),
            ArchitectureNode(
                node_id="merge",
                label="Merge gate",
                plain_summary="Checks work before merge.",
                status="blocked",
            ),
        ],
        questions=["Does the merge gate cover migrations?"],
    )

    brief = build_architecture_brief(architecture)
    rendered = render_architecture_brief(brief)

    assert brief.status_counts == {"built": 2, "blocked": 1}
    assert len(brief.evidence_gaps) == 2
    assert "2/3 architecture node(s) are built; 1 blocked." in brief.summary
    assert "Resolve or explicitly defer blocked architecture node(s): Merge gate." in rendered
    assert "Dashboard: Built node has no evidence references" in rendered
    assert "Does the merge gate cover migrations?" in rendered


def test_code_architecture_check_flags_changed_code_missing_from_map(tmp_path: Path) -> None:
    (tmp_path / "src" / "demo").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "storage.py").write_text("def save(): pass\n")
    phases = default_phases("Ship storage")
    phases[0].status = PhaseStatus.ACCEPTED
    phases[0].evidence = Evidence(
        changed_files=["src/demo/storage.py"],
        checks_run=["pytest"],
        acceptance_met=["Storage changed."],
        confidence=0.9,
    )
    snapshot = GoalSnapshot(
        goal_id="demo",
        objective="Ship storage",
        topology=WorktreeLease(
            base_repo=str(tmp_path),
            base_branch="main",
            worktree_path=str(tmp_path),
            branch="goal/demo",
        ),
        phases=phases,
        current_phase="P2",
        architecture=GoalArchitectureMap(
            title="Demo architecture",
            overview="Only describes dashboard work.",
            nodes=[
                ArchitectureNode(
                    node_id="dashboard",
                    label="Dashboard",
                    plain_summary="Shows progress.",
                    status="built",
                    evidence_refs=["src/demo/missing.py"],
                )
            ],
        ),
    )

    report = analyze_code_architecture(snapshot, tmp_path)
    rendered = render_architecture_check_report(report)

    assert report.passed is False
    assert any("src/demo/storage.py" in finding.summary for finding in report.findings)
    assert any("src/demo/missing.py" in finding.summary for finding in report.findings)
    assert "Code-Derived Architecture Check" in rendered
    assert "Overall: needs attention" in rendered


def test_code_architecture_check_passes_when_changed_code_is_represented(tmp_path: Path) -> None:
    (tmp_path / "src" / "demo").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "storage.py").write_text("def save(): pass\n")
    phases = default_phases("Ship storage")
    phases[0].status = PhaseStatus.ACCEPTED
    phases[0].evidence = Evidence(
        changed_files=["src/demo/storage.py"],
        checks_run=["pytest"],
        acceptance_met=["Storage changed."],
        confidence=0.9,
    )
    snapshot = GoalSnapshot(
        goal_id="demo",
        objective="Ship storage",
        topology=WorktreeLease(
            base_repo=str(tmp_path),
            base_branch="main",
            worktree_path=str(tmp_path),
            branch="goal/demo",
        ),
        phases=phases,
        current_phase="P2",
        architecture=GoalArchitectureMap(
            title="Demo architecture",
            overview="Storage work.",
            nodes=[
                ArchitectureNode(
                    node_id="storage",
                    label="Storage",
                    plain_summary="Persists data.",
                    status="built",
                    evidence_refs=["src/demo/storage.py"],
                )
            ],
        ),
    )

    report = analyze_code_architecture(snapshot, tmp_path)

    assert report.passed is True
    assert report.findings == []


def test_mermaid_sanitizes_node_ids_and_labels() -> None:
    snapshot = GoalSnapshot(
        goal_id="demo",
        objective='Ship "quoted" view',
        topology=WorktreeLease(
            base_repo="/repo", base_branch="main", worktree_path="/repo", branch="goal/demo"
        ),
        phases=default_phases('Ship "quoted" view'),
        current_phase="P1",
    )

    diagram = render_mermaid(architecture_for_snapshot(snapshot))

    assert 'n_P1["Confirm outcome and plan' in diagram
    assert '"quoted"' not in diagram


@pytest.fixture
def cli_repo(tmp_path: Path, monkeypatch):
    """A goal in a git folder, with folders a test may lock; they are unlocked after it."""
    repo = tmp_path / "repo"
    (repo / "locked").mkdir(parents=True)
    (repo / "src" / "pkg").mkdir(parents=True)
    for name in ("README.md", "locked/notes.txt", "locked/mod.py", "src/pkg/a.py"):
        (repo / name).write_text("x = 1\n")
    for cmd in (
        ["git", "init", "-q", "-b", "feature"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True)
    create_goal("answer it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    yield repo
    for path in (repo / "locked", repo / "src" / "pkg", repo / "locked" / "notes.txt"):
        path.chmod(0o700)


def _lock(path: Path, mode: int = 0o000) -> None:
    opens = os.X_OK if path.is_dir() else os.R_OK
    path.chmod(mode)
    if os.access(path, opens):
        pytest.skip("this user can open a path without permission")


def _changed(repo: Path, *paths: str) -> None:
    check = {"covers": "P1.C1", "kind": "auto", "command": "test -f README.md"}
    evidence = {"changed_files": list(paths), "verifications": [check]}
    (repo / "ev.json").write_text(json.dumps(evidence))
    result = runner.invoke(app, ["phase", "evidence", "P1", "--file", "ev.json"])
    assert result.exit_code == 0, result.output


def _no_command_crashes() -> None:
    for command in (
        "check", "brief", "finish", "next --agent claude", "view", "dashboard",
        "validate", "validate --strict", "phase verify P1",
    ):
        result = runner.invoke(app, command.split())
        assert result.exception is None or isinstance(result.exception, SystemExit), (
            f"goals {command}: {result.exception!r}"
        )


def test_an_unreadable_changed_file_is_said_not_a_crash(cli_repo: Path) -> None:
    _changed(cli_repo, "locked/notes.txt", "locked/mod.py", "gone/x.txt")
    _lock(cli_repo / "locked")

    _no_command_crashes()

    assert "cannot be read: locked/" in runner.invoke(app, ["check"]).output
    out = runner.invoke(app, ["architecture", "check"]).output  # every finding, none cut
    assert "path cannot be read: locked/notes.txt" in out
    assert "path cannot be read: locked/mod.py" in out
    assert "path does not exist: locked/" not in out
    assert "path does not exist: gone/x.txt" in out


def test_a_source_folder_that_cannot_be_entered_is_not_a_crash(cli_repo: Path) -> None:
    mapped = {
        "title": "m",
        "overview": "o",
        "nodes": [
            {"node_id": "n", "label": "l", "plain_summary": "p", "status": "built",
             "evidence_refs": ["README.md"]}
        ],
    }
    (cli_repo / "map.json").write_text(json.dumps(mapped))
    assert runner.invoke(app, ["architecture", "update", "--file", "map.json"]).exit_code == 0
    # Its names can be listed, and nothing in it can be looked at.
    _lock(cli_repo / "src" / "pkg", 0o600)

    _no_command_crashes()


#: The changed file sits in a folder without permission, or is without it itself.
_LOCKED = pytest.mark.parametrize("locked", ["locked", "locked/notes.txt"], ids=["folder", "file"])


@_LOCKED
def test_the_audit_says_a_hashed_file_cannot_be_read(cli_repo: Path, locked: str) -> None:
    _changed(cli_repo, "locked/notes.txt")
    assert runner.invoke(app, ["phase", "verify", "P1"]).exit_code == 0  # hashed while readable
    _lock(cli_repo / locked)

    result = runner.invoke(app, ["validate", "--strict"])

    assert result.exit_code == 1, repr(result.exception)  # a mismatch, never "unchanged"
    assert "locked/notes.txt (cannot be read)" in result.output
    _no_command_crashes()


@_LOCKED
def test_verify_keeps_its_results_when_a_changed_file_cannot_be_read(
    cli_repo: Path, locked: str
) -> None:
    _changed(cli_repo, "locked/notes.txt")
    _lock(cli_repo / locked)

    result = runner.invoke(app, ["phase", "verify", "P1"])

    assert result.exit_code == 0, repr(result.exception)
    evidence = load_active_snapshot(cli_repo).phases[0].evidence
    assert evidence.verifications[0].ran and evidence.verifications[0].passed
    (artifact,) = evidence.artifacts
    assert (artifact.sha256, artifact.missing, artifact.error) == ("", False, "cannot be read")
    _no_command_crashes()
