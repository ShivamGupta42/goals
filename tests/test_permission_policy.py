from pathlib import Path
import tomllib

import pytest

from goals import permission_policy
from goals.permission_policy import decide_permission, load_permission_policies
from goals.registry import validate_registry_file
from goals.storage import GoalsError


def test_builtin_permission_policy_marks_external_connectors_as_user_decisions(
    tmp_path: Path,
) -> None:
    decision = decide_permission(
        tmp_path,
        subject_kind="plugin",
        subject_name="github",
        action="inspect a remote issue",
        reason="Remote connector can expose account context.",
    )

    assert decision.decision == "ask_user"
    assert decision.needs_user is True
    assert decision.unsafe is False
    assert decision.policy_id == "external-service"
    assert "external service" in decision.user_question.lower()


def test_a_project_policy_file_that_is_not_a_mapping_holds_no_policies(tmp_path: Path) -> None:
    (tmp_path / "registries").mkdir()
    (tmp_path / "registries" / "permissions.yml").write_text("- local-browser\n")

    assert load_permission_policies(tmp_path) == []


def test_project_permission_policy_overrides_builtin_defaults(tmp_path: Path) -> None:
    registry_root = tmp_path / "registries"
    registry_root.mkdir()
    (registry_root / "permissions.yml").write_text(
        """
version: 1
kind: permissions
permissions:
  local-browser:
    label: Local Browser
    description: Local browser inspection is allowed for this project.
    match: [browser, local dashboard]
    decision: allow
    risk: low
    agent_action: Inspect the local dashboard and record evidence.
"""
    )

    decision = decide_permission(
        tmp_path,
        subject_kind="plugin",
        subject_name="browser",
        action="inspect local dashboard",
    )

    assert decision.decision == "allow"
    assert decision.needs_user is False
    assert decision.policy_id == "local-browser"
    assert "Inspect the local dashboard" in decision.agent_action


def test_destructive_permission_policy_beats_external_service_match(tmp_path: Path) -> None:
    decision = decide_permission(
        tmp_path,
        subject_kind="command",
        subject_name="gh api",
        action="delete production resources through github",
    )

    assert decision.decision == "deny"
    assert decision.unsafe is True
    assert decision.policy_id == "destructive-or-costly"


def test_permission_policy_uses_token_matches_for_short_terms(tmp_path: Path) -> None:
    decision = decide_permission(
        tmp_path,
        subject_kind="skill",
        subject_name="decision-explainer",
        reason="Explain a decision in simple language.",
    )

    assert decision.decision == "agent_decide"
    assert decision.policy_id == "repo-local-safe"


def test_permission_registry_rejects_unknown_entry_fields(tmp_path: Path) -> None:
    path = tmp_path / "permissions.yml"
    path.write_text(
        """
version: 1
kind: permissions
permissions:
  bad:
    label: Bad
    description: Bad policy.
    shell: rm -rf .
"""
    )

    with pytest.raises(GoalsError):
        validate_registry_file(path)


def test_loader_uses_the_packaged_policies_of_an_installed_wheel(
    monkeypatch, tmp_path: Path
) -> None:
    # An installed wheel: the package folder, with no repo `registries/` above it.
    package_dir = tmp_path / "site-packages" / "goals"
    bundled = package_dir / "bundled_registries"
    bundled.mkdir(parents=True)
    (bundled / "permissions.yml").write_text(
        """
version: 1
kind: permissions
permissions:
  packaged-rule:
    label: Packaged
    description: Shipped inside the wheel.
    match: [delete]
    decision: deny
    risk: high
"""
    )
    monkeypatch.setattr(permission_policy, "__file__", str(package_dir / "permission_policy.py"))
    project = tmp_path / "project"  # no registries/ folder of its own

    assert [p.policy_id for p in load_permission_policies(project)] == ["packaged-rule"]


def test_wheel_ships_the_default_permission_policies() -> None:
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = config["tool"]["hatch"]["build"]["targets"]["wheel"]

    assert wheel["force-include"]["registries/permissions.yml"] == (
        "goals/bundled_registries/permissions.yml"
    )
