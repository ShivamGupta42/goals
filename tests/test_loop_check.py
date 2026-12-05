import pytest

from goals.loop_builder import LoopDesign, LoopPhase
from goals.loop_check import apply_fixes, check_loop
from goals.skill_discovery import DiscoveredSkill


def _skills() -> list[DiscoveredSkill]:
    return [
        DiscoveredSkill(
            name="known-skill",
            description="A real skill.",
            sources=["claude"],
            agents=["claude"],
            path="/c/known-skill/SKILL.md",
        ),
        DiscoveredSkill(
            name="bundled-skill",
            description="Bundled but not installed.",
            sources=["bundled"],
            agents=[],
            path="/b/bundled-skill/SKILL.md",
        )
    ]


def _codes(design: LoopDesign, **kw) -> set[str]:
    return {f.code for f in check_loop(design, **kw).findings}


def _healthy() -> LoopDesign:
    return LoopDesign(
        objective="Healthy loop",
        definition_of_done=["All phases accepted."],
        phases=[
            LoopPhase(
                phase_id="P1",
                title="Plan",
                goal="Turn the objective into a definition of done.",
                acceptance_criteria=["The definition of done is visible and tests pass."],
                termination_conditions=["The user approves the plan."],
                skills=["known-skill"],
            ),
            LoopPhase(
                phase_id="P2",
                title="Execute",
                goal="Make the change.",
                acceptance_criteria=["The new test passes and evidence is recorded."],
            ),
        ],
    )


def test_healthy_loop_passes_clean() -> None:
    report = check_loop(_healthy(), skills=_skills())
    assert report.passed
    assert report.findings == []


# --- one failing fixture per defect class ---------------------------------- #
def test_detects_no_phases() -> None:
    assert "no-phases" in _codes(LoopDesign(objective="empty"), skills=_skills())


def test_detects_no_termination() -> None:
    design = LoopDesign(
        phases=[LoopPhase(phase_id="P1", title="P", acceptance_criteria=["A test passes."])]
    )
    assert "no-termination" in _codes(design, skills=_skills())


def test_profile_termination_does_not_hide_missing_authored_stop() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                validation_profiles=["imported-loop"],
            )
        ]
    )

    assert "no-termination" in _codes(design, skills=_skills())


def test_detects_no_acceptance_anywhere() -> None:
    design = LoopDesign(
        phases=[LoopPhase(phase_id="P1", title="P", termination_conditions=["User approves."])]
    )
    assert "no-acceptance" in _codes(design, skills=_skills())


def test_detects_vague_acceptance() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["It works properly"],
                termination_conditions=["Done."],
            )
        ]
    )
    assert "vague-acceptance" in _codes(design, skills=_skills())


def test_detects_duplicate_phase_id() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(phase_id="P1", title="A", acceptance_criteria=["A test passes."]),
            LoopPhase(phase_id="P1", title="B", termination_conditions=["Done."]),
        ]
    )
    assert "duplicate-phase-id" in _codes(design, skills=_skills())


def test_detects_duplicate_phase_content() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="Plan",
                goal="same",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
            ),
            LoopPhase(phase_id="P2", title="Plan", goal="same", acceptance_criteria=["Renders."]),
        ]
    )
    assert "duplicate-phase" in _codes(design, skills=_skills())


def test_detects_empty_phase() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="Real",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
            ),
            LoopPhase(phase_id="P2", title="Hollow"),
        ]
    )
    assert "empty-phase" in _codes(design, skills=_skills())


def test_detects_unknown_skill() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
                skills=["ghost-skill"],
            )
        ]
    )
    assert "unknown-skill" in _codes(design, skills=_skills())


def test_detects_bundled_skill_that_is_not_installed() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
                skills=["bundled-skill"],
            )
        ]
    )
    report = check_loop(design, skills=_skills())

    assert "skill-not-installed" in {finding.code for finding in report.findings}
    finding = next(finding for finding in report.findings if finding.code == "skill-not-installed")
    assert "only bundled" in finding.summary
    assert "goals skills install --target both" in finding.suggested_fix


def test_detects_skill_missing_for_target_agent() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
                skills=["known-skill"],
            )
        ]
    )
    report = check_loop(design, skills=_skills(), target_agent="codex")

    assert "skill-not-installed" in {finding.code for finding in report.findings}
    finding = next(finding for finding in report.findings if finding.code == "skill-not-installed")
    assert "for codex" in finding.summary
    assert "~/.agents/skills" in finding.suggested_fix


def test_detects_missing_evidence_requirement() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["The dashboard renders the loop."],
                termination_conditions=["Done."],
            )
        ]
    )
    # "renders" is concrete (not vague) but mentions no evidence/test/check.
    codes = _codes(design, skills=_skills())
    assert "no-evidence-requirement" in codes
    assert "vague-acceptance" not in codes


def test_evidence_signal_uses_word_boundaries_not_substrings() -> None:
    # "checkout" must not satisfy the evidence requirement via the "check" stem.
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["The checkout page loads for the user."],
                termination_conditions=["Done."],
            )
        ]
    )
    assert "no-evidence-requirement" in _codes(design, skills=_skills())


def test_vague_check_does_not_fire_on_innocent_substrings() -> None:
    # "fetch" contains "etc"; a real, testable criterion must not be flagged.
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["The CSV is sorted and a test fetches the rows."],
                termination_conditions=["Done."],
            )
        ]
    )
    assert "vague-acceptance" not in _codes(design, skills=_skills())


# --- auto-fix -------------------------------------------------------------- #
def test_fix_adds_termination_and_evidence() -> None:
    design = LoopDesign(
        phases=[LoopPhase(phase_id="P1", title="P", acceptance_criteria=["The dashboard renders."])]
    )
    fixed, changes = apply_fixes(design, skills=_skills())
    assert changes
    report = check_loop(fixed, skills=_skills())
    assert "no-termination" not in {f.code for f in report.findings}
    assert "no-evidence-requirement" not in {f.code for f in report.findings}


def test_fix_resolves_duplicate_ids() -> None:
    design = LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="A",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
            ),
            LoopPhase(phase_id="P1", title="B", acceptance_criteria=["A test passes."]),
        ]
    )
    fixed, changes = apply_fixes(design, skills=_skills())
    ids = [p.phase_id for p in fixed.phases]
    assert len(ids) == len(set(ids))
    assert any("Reassigned" in change for change in changes)


def test_fix_is_idempotent() -> None:
    design = LoopDesign(
        phases=[LoopPhase(phase_id="P1", title="P", acceptance_criteria=["The dashboard renders."])]
    )
    fixed_once, _ = apply_fixes(design, skills=_skills())
    fixed_twice, changes = apply_fixes(fixed_once, skills=_skills())
    assert changes == []
    assert fixed_twice == fixed_once


def test_fix_is_a_no_op_on_a_healthy_loop() -> None:
    healthy = _healthy()
    fixed, changes = apply_fixes(healthy, skills=_skills())
    assert changes == []
    assert fixed == healthy


def _new_skill(name: str) -> DiscoveredSkill:
    return DiscoveredSkill(
        name=name,
        description="Renamed skill.",
        sources=["claude", "codex"],
        agents=["claude", "codex"],
        path=f"/c/{name}/SKILL.md",
    )


def _design_with_skill(name: str) -> LoopDesign:
    return LoopDesign(
        phases=[
            LoopPhase(
                phase_id="P1",
                title="P",
                acceptance_criteria=["A test passes."],
                termination_conditions=["Done."],
                skills=[name],
            )
        ]
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [("goals-problem-solving", "goals-plan"), ("goals-critique", "goals-reflect")],
)
def test_retired_skill_name_counts_as_present_when_replacement_exists(old: str, new: str) -> None:
    codes = _codes(_design_with_skill(old), skills=[_new_skill(new)])
    assert "unknown-skill" not in codes
    assert "skill-not-installed" not in codes


def test_retired_skill_name_still_unknown_when_replacement_is_missing() -> None:
    codes = _codes(_design_with_skill("goals-critique"), skills=_skills())
    assert "unknown-skill" in codes


def test_unrelated_unknown_skill_still_warns_next_to_renamed_skills() -> None:
    skills = [_new_skill("goals-plan"), _new_skill("goals-reflect")]
    design = _design_with_skill("ghost-skill")
    assert "unknown-skill" in _codes(design, skills=skills)
