"""A check whose command can never fail proves nothing.

``is_empty_check`` reads the command text only. Under ``GOALS_UNATTENDED`` such a
check no longer covers an acceptance criterion; in a watched run it still counts
and the review, accept, ``goals check`` and ``goals brief`` output warn about it.
Nothing about it is stored.
"""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals.brief import build_goal_brief
from goals.cli import app
from goals.empty_checks import empty_check_warnings, empty_checks, is_empty_check, shown_command
from goals.issues import analyze_goal_issues
from goals.models import (
    CheckpointKind,
    CheckpointStatus,
    Evidence,
    GateFactType,
    GateVerdict,
    PhaseStatus,
    Verification,
)
from goals.phase_workflows import (
    accept_phase,
    record_phase_evidence,
    review_phase_workflow,
    verify_phase_workflow,
)
from goals.checkpoint_workflows import property_state, record_checkpoint
from goals.runtime import active_goal_dir, create_goal, load_active_snapshot, transition_phase
from goals.storage import GoalsError

ENV = "GOALS_UNATTENDED"
REAL_CHECK = "test -f README.md"  # the demo repo has one, so this passes and can fail

# --------------------------------------------------------------------------- #
# (a) The rule: what is flagged and what never is
# --------------------------------------------------------------------------- #
MUST_FLAG = [
    "true",
    ":",
    "exit 0",
    "/bin/true",
    "/usr/bin/true",
    "  true  ",
    "echo ok",
    "echo 'all checks passed'",
    'echo "done" "really"',
    "printf ok",
    "printf 'ok\\n'",
    "test 1",
    "[ 1 ]",
    "[[ 1 ]]",
    "true; true",
    "echo one;echo two",
    "true && true",
    "echo ok && exit 0",
    "echo a || echo b",
    "echo ok\ntrue",
    "true # nothing to see",
    "echo 'a && b'",
    "pytest || true",
    "make test || true",
    "npm test || :",
    "pytest -q || exit 0",
    "pytest -q || /bin/true",
    "cd app && ./run-tests.sh || true",
    "pytest | tee out.txt || true",
    "a; b && c || true",
    "set +e; pytest -q || true",
    "set -e; pytest || true",
    "set -e; set +e; pytest; ruff check . || true",
    "set -o pipefail; pytest; ruff check . || true",
    "pytest -k exit || true",
    "pytest -k return -x || true",
    "grep -r trap src || true",
    "pytest || exit 0; make lint || true",
    "pytest || return 0; make lint || true",
    "pytest; true",
    "pytest\ntrue",
    "pytest -q;true",
    "make test; exit 0",
    "cd app; pytest -q; :",
    "pytest && ruff check .; /bin/true",
    "pytest || exit 0; make lint; true",
    "pytest; echo done",
    "pytest -q\necho 'tests finished'",
    "make test; printf ok",
    "pytest || echo failed",
    "pytest || exit 0; make lint; echo done",
    "set +e; pytest; true",
]

MUST_NOT_FLAG = [
    "pytest",
    "pytest -q tests/",
    "python -m pytest -x tests/test_a.py",
    "npm test",
    "make test",
    "cargo test",
    "go test ./...",
    "./scripts/check.sh",
    "bash check.sh",
    "python -c 'assert 1 + 1 == 2'",
    "test -f README.md",
    "[ -f out.txt ]",
    '[ "$X" = ok ]',
    '[ "$X" ]',
    "test 1 = 2",
    "test",
    "grep -q needle haystack.txt",
    "true && pytest",
    "pytest && true",
    "echo start; pytest -q",
    "echo ok | grep -q no",
    "echo ok > out.txt",
    "echo $(pytest -q)",
    'echo "$(pytest -q)"',
    "echo `pytest -q`",
    "(pytest || true)",
    "pytest -k 'a || true'",
    "exit 1",
    "exit",
    "false",
    "true_check.sh",
    "echo_test.sh",
    "FOO=1 true",
    "echo 'unterminated",
    "true &&",
    "set -e; pytest; ruff check . || true",
    "pytest || exit 1; echo done || true",
    "set -e\npytest -q\nrm -rf build || true",
    "set -eu; pytest; ruff check . || true",
    "set -euo pipefail; pytest; ruff check . || true",
    "set -o errexit; pytest; ruff check . || true",
    "pytest || exit; x || true",
    "pytest || return 2; x || true",
    "set -e; pytest; true",
    "set -e\npytest -q\ntrue",
    "pytest || exit 1; true",
    "pytest; exit 1",
    "set -e; pytest; echo done",
    "pytest || exit 1; echo done",
    "pytest; echo done > out.txt",
    "pytest; echo done | tee out.txt",
    "pytest; echo $(pytest -q)",
    "true; pytest",
    "",
    "   ",
]


@pytest.mark.parametrize("command", MUST_FLAG)
def test_commands_that_can_never_fail_are_flagged(command: str) -> None:
    assert is_empty_check(command) is True


@pytest.mark.parametrize("command", MUST_NOT_FLAG)
def test_real_checks_are_never_flagged(command: str) -> None:
    assert is_empty_check(command) is False


def test_the_tables_are_big_enough_to_mean_something() -> None:
    assert len(MUST_FLAG) >= 10 and len(MUST_NOT_FLAG) >= 10
    assert not set(MUST_FLAG) & set(MUST_NOT_FLAG)


def test_judging_a_command_never_runs_it(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    assert is_empty_check(f"touch {marker}; true") is True  # ends in `true`; still not run
    assert is_empty_check(f"echo ok > {marker}") is False
    # The shell skips the `touch`, so this always exits 0; it is still not run.
    assert is_empty_check(f"true || touch {marker}") is True
    assert not marker.exists()


def test_only_automatic_checks_are_flagged() -> None:
    checks = [
        Verification(covers="P1.C1", kind="auto", command="true"),
        Verification(covers="P1.C2", kind="auto", command=REAL_CHECK),
        Verification(covers="P1.C3", kind="manual", rationale="looked at it", command="true"),
        Verification(covers="P1.C4", kind="auto"),
    ]
    assert [v.covers for v in empty_checks(checks)] == ["P1.C1"]


def test_the_shown_command_is_one_short_line_that_fits_a_code_span() -> None:
    assert shown_command("echo `date`\n  true") == "echo 'date' true"
    long = shown_command("echo " + "x" * 200)
    assert len(long) == 60 and long.endswith("…")


def test_warnings_name_the_check_and_stop_at_three() -> None:
    checks = [
        Verification(verification_id=f"V{i}", covers=f"P1.C{i}", kind="auto", command="true")
        for i in range(1, 6)
    ]
    lines = empty_check_warnings(checks)
    assert len(lines) == 4
    assert lines[0] == (
        "Warning: check V1 (covers P1.C1) runs `true`, which always succeeds, so it proves "
        "nothing. Replace it with a command that fails when the work is wrong."
    )
    assert "2 more check(s) always succeed too" in lines[3]
    assert empty_check_warnings([]) == []


# --------------------------------------------------------------------------- #
# A goal in a throwaway repo
# --------------------------------------------------------------------------- #
def _git_repo(path: Path) -> Path:
    path.mkdir()
    for cmd in (
        ["git", "init", "-q", "-b", "feature"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
    ):
        subprocess.run(cmd, cwd=path, check=True)
    (path / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    repo = _git_repo(tmp_path / "repo")
    create_goal("ship it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def unattended(monkeypatch) -> None:
    monkeypatch.setenv(ENV, "1")


def _criteria(repo: Path) -> list[str]:
    phase = load_active_snapshot(repo).phases[0]
    return [f"{phase.phase_id}.C{i}" for i in range(1, len(phase.acceptance_criteria) + 1)]


def _record(repo: Path, commands: dict[str, list[str]]) -> None:
    """Record P1 evidence: for each criterion id, one auto check per command."""
    record_phase_evidence(
        repo,
        "P1",
        Evidence(
            acceptance_met=["done"],
            verifications=[
                Verification(covers=covers, kind="auto", command=command)
                for covers, found in commands.items()
                for command in found
            ],
        ),
    )


def _all_criteria(repo: Path, *commands: str) -> dict[str, list[str]]:
    return {covers: list(commands) for covers in _criteria(repo)}


def _check_ids(repo: Path) -> dict[str, str]:
    """verification id by the command it runs (first one wins)."""
    found: dict[str, str] = {}
    for v in load_active_snapshot(repo).phases[0].evidence.verifications:
        found.setdefault(v.command, v.verification_id)
    return found


# --------------------------------------------------------------------------- #
# (b) Unattended: a check that can never fail does not cover a criterion
# --------------------------------------------------------------------------- #
def test_unattended_phase_with_only_a_true_check_cannot_be_accepted(repo: Path, unattended) -> None:
    criteria = _criteria(repo)
    _record(repo, _all_criteria(repo, "true"))
    assert verify_phase_workflow(repo, "P1").passed  # `true` really exits 0

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS
    unverified = [f for f in result.findings if f.fact_type == GateFactType.CRITERION_UNVERIFIED]
    assert [f.ref for f in unverified] == criteria
    message = unverified[0].message
    check_id = _check_ids(repo)["true"]
    assert ENV in message
    assert f"check {check_id} (`true`)" in message
    assert "always succeeds, so it proves nothing" in message
    assert "goals phase verify" in message and "user checkpoint" in message
    assert any(
        f.fact_type == GateFactType.NO_PASSING_CHECK and "`true`" in f.message
        for f in result.findings
    )
    with pytest.raises(GoalsError, match="Latest phase review must pass"):
        accept_phase(repo, "P1")
    assert load_active_snapshot(repo).phases[0].status != PhaseStatus.ACCEPTED


@pytest.mark.parametrize(
    "command",
    ["echo ok", "exit 0", ":", "true && true", "test -f nope.txt || true", "[ 1 ]", "printf ok"],
)
def test_unattended_other_always_succeeding_commands_do_not_count_either(
    repo: Path, unattended, command: str
) -> None:
    _record(repo, _all_criteria(repo, command))
    assert verify_phase_workflow(repo, "P1").passed

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS
    assert {f.ref for f in result.findings if f.fact_type == GateFactType.CRITERION_UNVERIFIED} == set(
        _criteria(repo)
    )


def test_unattended_a_real_check_per_criterion_passes_even_beside_a_true_one(
    repo: Path, unattended
) -> None:
    _record(repo, _all_criteria(repo, "true", REAL_CHECK))
    assert verify_phase_workflow(repo, "P1").passed

    result = review_phase_workflow(repo, "P1")

    assert result.verdict == GateVerdict.PASS
    assert result.findings == []


def test_unattended_review_names_only_the_criteria_left_to_an_empty_check(
    repo: Path, unattended
) -> None:
    first, *rest = _criteria(repo)
    _record(repo, {first: [REAL_CHECK], **{covers: ["true"] for covers in rest}})
    verify_phase_workflow(repo, "P1")

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS
    refs = [f.ref for f in result.findings if f.fact_type == GateFactType.CRITERION_UNVERIFIED]
    assert refs == rest
    assert not any(f.fact_type == GateFactType.NO_PASSING_CHECK for f in result.findings)


def test_unattended_review_message_without_an_empty_check_is_unchanged(
    repo: Path, unattended
) -> None:
    # Only the new case adds a sentence; a manual check reads exactly as it did.
    record_phase_evidence(
        repo,
        "P1",
        Evidence(
            acceptance_met=["done"],
            verifications=[
                Verification(covers=c, kind="manual", rationale="looked at it")
                for c in _criteria(repo)
            ],
        ),
    )
    result = review_phase_workflow(repo, "P1")
    message = next(
        f.message for f in result.findings if f.fact_type == GateFactType.CRITERION_UNVERIFIED
    )
    assert "does not count either" not in message
    assert "a manual, production or waived check does not count. Add an auto check" in message


def test_unattended_goal_check_agrees_with_review(repo: Path, unattended) -> None:
    _record(repo, _all_criteria(repo, "true"))
    verify_phase_workflow(repo, "P1")

    report = analyze_goal_issues(load_active_snapshot(repo))

    assert any(
        issue.area == "gate" and "P1 is not ready for review" in issue.summary
        for issue in report.issues
    )


# --------------------------------------------------------------------------- #
# (c) Watched: warn, never block
# --------------------------------------------------------------------------- #
def _flow(repo: Path, command: str) -> CliRunner:
    """Record evidence with this command on every criterion and run verify through the CLI."""
    runner = CliRunner()
    evidence = repo / "evidence-P1.json"
    evidence.write_text(
        json.dumps(
            {
                "checks_run": [command],
                "verifications": [
                    {"covers": covers, "kind": "auto", "command": command}
                    for covers in _criteria(repo)
                ],
            }
        )
    )
    for args in (["phase", "evidence", "P1", "--file", str(evidence)], ["phase", "verify", "P1"]):
        assert runner.invoke(app, args).exit_code == 0
    return runner


def _warning(repo: Path, command: str = "true") -> str:
    check_id = _check_ids(repo)[command]
    return (
        f"Warning: check {check_id} (covers P1.C1) runs `{command}`, which always succeeds, "
        "so it proves nothing."
    )


def test_watched_review_and_accept_warn_but_behave_as_before(repo: Path) -> None:
    runner = _flow(repo, "true")
    warning = _warning(repo)

    review = runner.invoke(app, ["phase", "review", "P1"])
    assert review.exit_code == 0
    assert "Evidence is verified by executed checks." in review.stdout
    assert warning in review.stdout

    accept = runner.invoke(app, ["phase", "accept", "P1"])
    assert accept.exit_code == 0
    assert "Accepted phase P1" in accept.stdout and warning in accept.stdout
    assert load_active_snapshot(repo).phases[0].status == PhaseStatus.ACCEPTED


def test_watched_warning_shows_when_a_review_fails_too(repo: Path) -> None:
    runner = _flow(repo, "true")
    record_phase_evidence(
        repo,
        "P1",
        Evidence(
            acceptance_met=["done"],
            verifications=[Verification(covers="P1.C1", kind="auto", command="true")],
        ),
    )
    review = runner.invoke(app, ["phase", "review", "P1"])
    assert review.exit_code == 1  # the other criteria have no check: as before
    assert "always succeeds, so it proves nothing" in review.stdout


def test_a_review_with_real_checks_prints_no_warning(repo: Path) -> None:
    runner = _flow(repo, REAL_CHECK)

    review = runner.invoke(app, ["phase", "review", "P1"])
    accept = runner.invoke(app, ["phase", "accept", "P1"])

    assert review.exit_code == 0 and accept.exit_code == 0
    assert "Warning:" not in review.stdout and "Warning:" not in accept.stdout
    assert "proves nothing" not in runner.invoke(app, ["check"]).stdout
    assert build_goal_brief(load_active_snapshot(repo)).proof_warnings == []


def test_watched_goal_check_lists_the_check_as_an_advisory_issue(repo: Path) -> None:
    runner = _flow(repo, "true")
    check_id = _check_ids(repo)["true"]

    report = analyze_goal_issues(load_active_snapshot(repo))
    ours = [i for i in report.issues if "prove" in i.summary]

    n = len(_criteria(repo))
    assert [(i.severity, i.area) for i in ours] == [("p2", "evidence")]  # one per phase
    assert ours[0].summary.startswith(f"P1 has {n} checks that always succeed")
    shown = runner.invoke(app, ["check"]).stdout
    assert f"P1 has {n} checks that always succeed, so they prove nothing (" in shown
    assert check_id in shown
    assert "Next: Replace them with a command that fails when the work is wrong" in shown


def test_watched_goal_check_names_a_single_empty_check_by_itself(repo: Path) -> None:
    first, *rest = _criteria(repo)
    _record(repo, {first: ["true"], **{covers: [REAL_CHECK] for covers in rest}})
    check_id = _check_ids(repo)["true"]

    ours = [i for i in analyze_goal_issues(load_active_snapshot(repo)).issues if "proves nothing" in i.summary]

    assert [i.summary for i in ours] == [f"P1 check {check_id} always succeeds, so it proves nothing."]
    assert ours[0].detail == f"{check_id} runs `true` and covers {first}."
    assert ours[0].suggested_action.startswith("Replace it with a command")


def test_watched_brief_shows_the_warning_under_progress_and_proof(repo: Path) -> None:
    runner = _flow(repo, "true")
    warning = _warning(repo)

    text = runner.invoke(app, ["brief"]).stdout
    section = text.split("## Progress and Proof")[1].split("## Technical Details")[0]
    assert f"- {warning}" in section

    as_json = json.loads(runner.invoke(app, ["brief", "--json"]).stdout)
    assert any(line.startswith(warning) for line in as_json["proof_warnings"])


def test_the_brief_keeps_warning_after_the_phase_is_accepted(repo: Path) -> None:
    runner = _flow(repo, "true")
    assert runner.invoke(app, ["phase", "review", "P1"]).exit_code == 0
    assert runner.invoke(app, ["phase", "accept", "P1"]).exit_code == 0

    assert "proves nothing" in runner.invoke(app, ["brief"]).stdout
    # `goals check` only lists a phase that is still open; the accept output already warned.
    assert "proves nothing" not in runner.invoke(app, ["check"]).stdout


def test_the_flag_is_computed_when_read_and_never_saved(repo: Path) -> None:
    runner = _flow(repo, "true")
    runner.invoke(app, ["phase", "review", "P1"])
    runner.invoke(app, ["phase", "accept", "P1"])

    goal_dir = active_goal_dir(repo)
    saved = "".join(
        (goal_dir / name).read_text(errors="replace")
        for name in ("events.jsonl", "goal.json")
        if (goal_dir / name).is_file()
    )
    assert "phase_accepted" in saved

    assert "proves nothing" not in saved and "always succeeds" not in saved
    assert "empty" not in Verification.model_fields
    assert set(Verification.model_fields) == {
        "verification_id",
        "covers",
        "kind",
        "command",
        "rationale",
        "ran",
        "passed",
        "output_excerpt",
        "ran_at",
        "exit_code",
        "output_sha256",
        "inputs",
        "input_sha256",
        "rerun_failed",
    }


# --------------------------------------------------------------------------- #
# Unattended: the same flag where an `auto` check proves an assumption or a property
# --------------------------------------------------------------------------- #
def _assume(repo: Path) -> str:
    """A load-bearing assumption bound to P1; returns its id."""
    done = CliRunner().invoke(
        app, ["assess", "assume", "The core premise holds", "--depends", "--phase", "P1"]
    )
    assert done.exit_code == 0, done.stdout
    return load_active_snapshot(repo).assumptions[0].assumption_id


def _want(repo: Path) -> str:
    """A `--proof auto` desired property bound to P1; returns its id."""
    done = CliRunner().invoke(
        app, ["assess", "want", "Logging takes under 5 seconds", "--proof", "auto", "--phase", "P1"]
    )
    assert done.exit_code == 0, done.stdout
    # Recording a want opens the first phase's alignment check; close it so review can pass.
    record_checkpoint(
        repo, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING, status=CheckpointStatus.NEEDS_USER
    )
    record_checkpoint(repo, "P1", "alignment", status=CheckpointStatus.PASSED, unverified=True)
    return load_active_snapshot(repo).desired_properties[0].property_id


def _record_with(repo: Path, target: str, command: str) -> None:
    """Real checks on every criterion, plus one check on `target` that runs `command`."""
    _record(repo, {**{covers: [REAL_CHECK] for covers in _criteria(repo)}, target: [command]})
    assert verify_phase_workflow(repo, "P1").passed


@pytest.mark.parametrize("make_target", [_assume, _want], ids=["assumption", "property"])
def test_unattended_an_always_succeeding_check_is_no_proof_for_a_target(
    repo: Path, unattended, make_target
) -> None:
    target = make_target(repo)
    _record_with(repo, target, "true")
    check_id = _check_ids(repo)["true"]

    result = review_phase_workflow(repo, "P1")

    assert result.verdict != GateVerdict.PASS
    (missing,) = [f for f in result.findings if f.fact_type == GateFactType.MISSING_FALSIFIER]
    assert missing.ref == target
    assert f"{ENV} is set, so check {check_id} (`true`) does not count either" in missing.message
    assert "its command always succeeds, so it proves nothing" in missing.message


@pytest.mark.parametrize("make_target", [_assume, _want], ids=["assumption", "property"])
def test_unattended_a_check_that_can_fail_still_proves_a_target(
    repo: Path, unattended, make_target
) -> None:
    target = make_target(repo)
    _record_with(repo, target, REAL_CHECK)

    assert review_phase_workflow(repo, "P1").verdict == GateVerdict.PASS


@pytest.mark.parametrize("make_target", [_assume, _want], ids=["assumption", "property"])
def test_watched_an_always_succeeding_check_still_proves_a_target(repo: Path, make_target) -> None:
    target = make_target(repo)
    _record_with(repo, target, "true")

    result = review_phase_workflow(repo, "P1")

    assert result.verdict == GateVerdict.PASS and result.findings == []


def test_unattended_accept_refuses_a_target_proven_only_by_an_always_succeeding_check(
    repo: Path, monkeypatch
) -> None:
    target = _want(repo)
    _record_with(repo, target, "true")
    assert review_phase_workflow(repo, "P1").verdict == GateVerdict.PASS  # watched: it counts
    check_id = _check_ids(repo)["true"]

    monkeypatch.setenv(ENV, "1")
    with pytest.raises(GoalsError, match="had to be proven") as refused:
        transition_phase(repo, "P1", "accept")

    assert target in str(refused.value)
    assert f"check {check_id} (`true`) does not count either" in str(refused.value)
    assert load_active_snapshot(repo).phases[0].status != PhaseStatus.ACCEPTED


def test_unattended_a_property_only_an_empty_check_covers_is_shown_as_not_proven(
    repo: Path, monkeypatch
) -> None:
    target = _want(repo)
    _record_with(repo, target, "true")
    wanted = load_active_snapshot(repo).desired_properties[0]

    assert property_state(load_active_snapshot(repo), wanted).startswith("proven by an automated")
    monkeypatch.setenv(ENV, "1")
    assert property_state(load_active_snapshot(repo), wanted).startswith("to be proven by")


def test_unattended_goal_check_says_an_accepted_property_was_not_proven(
    repo: Path, monkeypatch
) -> None:
    target = _want(repo)
    _record_with(repo, target, "true")
    assert review_phase_workflow(repo, "P1").verdict == GateVerdict.PASS
    accept_phase(repo, "P1")  # watched: accepted
    snapshot = load_active_snapshot(repo)
    assert not any("without proving" in i.summary for i in analyze_goal_issues(snapshot).issues)

    monkeypatch.setenv(ENV, "1")

    assert any(
        f"accepted without proving desired property {target}" in i.summary
        for i in analyze_goal_issues(snapshot).issues
    )


# --------------------------------------------------------------------------- #
# A `||` or `&&` chain that an earlier part already decided
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "command",
    [
        "true || false",
        "echo ok || false",
        "false || true || false",
        "pytest; true || false",
        # A quoted or escaped `&` is only text, not a background operator.
        'true || echo "a & b"',
        "true || echo a \\& b",
    ],
)
def test_flags_a_chain_an_earlier_part_decides(command: str) -> None:
    assert is_empty_check(command)


@pytest.mark.parametrize(
    "command",
    [
        "false || false",
        "true && false",
        "pytest || false",
        "true || false; pytest",
        "true && pytest",
        "true || false && pytest",
        # A lone `&` ends the list, so the check after it still runs.
        "true || false & pytest",
    ],
)
def test_does_not_flag_a_chain_that_can_still_fail(command: str) -> None:
    assert not is_empty_check(command)


@pytest.mark.parametrize("command", ["true & exit 1; true", "true & set -e; pytest; true"])
def test_an_exit_behind_a_lone_ampersand_is_seen(command: str) -> None:
    assert not is_empty_check(command)


def test_a_background_process_alone_does_not_hide_a_trailing_true() -> None:
    assert is_empty_check("server & pytest; true")


def test_under_set_e_the_step_after_a_lone_ampersand_is_judged() -> None:
    assert not is_empty_check("set -e; true & pytest; true")


@pytest.mark.parametrize(
    "command",
    [
        # The foreground piece cannot fail.
        "set -e; pytest & true; true",
        # A backgrounded `set -e` does not reach the shell that runs the rest.
        "set -e & pytest; true",
        # `&` sends the whole `&&` or `||` list before it to the background.
        "set -e && true & false; true",
        # A quoted or escaped `&` starts nothing.
        'set -e; echo "a & b" > out; true',
        "set -e; echo a \\& b > out; true",
    ],
)
def test_under_set_e_only_a_foreground_step_stops_the_command(command: str) -> None:
    assert is_empty_check(command)


@pytest.mark.parametrize(
    "command",
    # A backgrounded `exit`, alone or in an `&&` list, ends only its own subshell.
    ["exit 1 & true; true", "set -e & pytest; true", "exit 1 && true & true; true"],
)
def test_a_backgrounded_piece_cannot_stop_the_command(command: str) -> None:
    assert is_empty_check(command)


@pytest.mark.parametrize(
    "command",
    [
        "true & exit 1; true",
        "true & set -e; pytest; true",
        # This `&` is inside `$(...)`, so the `exit` around it is in the foreground.
        "exit 1 $(true & echo x); true",
    ],
)
def test_a_foreground_piece_can_stop_the_command(command: str) -> None:
    assert not is_empty_check(command)


@pytest.mark.parametrize(
    "command",
    [
        "exit 0 ; false & exit 1 ; true",
        "exit 0 ; pytest",
        "pytest; exit 0; exit 1",
        # The `|| false` is skipped because the `set -e` before it succeeds.
        "true & set -e || false ; true",
        "set -e; false || true || false; true",
    ],
)
def test_nothing_after_an_exit_0_or_in_a_skipped_part_can_fail(command: str) -> None:
    assert is_empty_check(command)


@pytest.mark.parametrize(
    "command",
    [
        "pytest || exit 1; exit 0; true",
        "set -e; pytest; exit 0",
        # Here the `exit 0` may never run: a block, a subshell, a pipe or a heredoc holds it.
        "false && {\nexit 0\n}; pytest",
        "if true; then :; else\nexit 0\nfi; pytest",
        "(\nexit 0\n)\npytest",
        "true |\nexit 0; pytest",
        "cat <<EOF\nexit 0\nEOF\npytest",
        "exit 0 > /nonexistent/out; pytest",
        "exit 0 & pytest",
        # A `&` later in the list sends the `exit 0` to the background.
        "exit 0 && true & pytest",
        "exit 0 || true & pytest; true && pytest",
        "exit 0 && { true; } & pytest",
    ],
)
def test_an_exit_0_that_may_not_run_cuts_nothing(command: str) -> None:
    assert not is_empty_check(command)
