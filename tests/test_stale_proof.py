"""A check records what it read; when that input changes, its proof no longer counts."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals import proof_inputs
from goals.cli import app
from goals.gates import review_phase
from goals.issues import analyze_goal_issues
from goals.models import Event, EventType, Evidence
from goals.runtime import append_event, create_goal, load_active_snapshot

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (
        ["git", "init", "-q", "-b", "feature"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
    ):
        subprocess.run(cmd, cwd=repo, check=True)
    (repo / "README.md").write_text("# demo\n")
    (repo / "data.csv").write_text("a\n1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    create_goal("answer it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    return repo


def _ok(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _fails(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 1, result.output
    return result.output


def _checks(phase_id: str = "P2", **extra) -> list[dict]:
    return [
        {"covers": f"{phase_id}.C{n}", "kind": "auto", "command": "test -f README.md", **extra}
        for n in (1, 2)
    ]


def _record(repo: Path, verifications: list[dict], phase_id: str = "P2") -> None:
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": verifications}))
    _ok("phase", "evidence", phase_id, "--file", str(path))


def _verifications(repo: Path, phase_id: str = "P2"):
    phase = next(p for p in load_active_snapshot(repo).phases if p.phase_id == phase_id)
    return phase.evidence.verifications


def _proven_on_data(repo: Path) -> None:
    _record(repo, _checks())
    _ok("phase", "verify", "P2", "--input", "data.csv")


def test_verify_stores_the_hash_of_each_input(repo: Path) -> None:
    _proven_on_data(repo)

    for check in _verifications(repo):
        assert check.inputs == ["data.csv"]
        assert len(check.input_sha256["data.csv"]) == 64
    _ok("phase", "review", "P2")


def test_changed_input_makes_the_proof_stale(repo: Path) -> None:
    _proven_on_data(repo)
    (repo / "data.csv").write_text("a\n2\n")

    out = _fails("phase", "review", "P2")

    assert "stale" in out and "data.csv" in out and "goals phase verify P2" in out
    assert "no valid verification" in out  # it no longer covers the criterion


def test_missing_input_makes_the_proof_stale(repo: Path) -> None:
    _proven_on_data(repo)
    (repo / "data.csv").unlink()

    assert "is missing" in _fails("phase", "review", "P2")


def test_input_changed_after_the_review_blocks_accept(repo: Path) -> None:
    _proven_on_data(repo)
    _ok("phase", "review", "P2")
    (repo / "data.csv").write_text("a\n2\n")

    out = _fails("phase", "accept", "P2")

    assert "stale" in out and "goals phase verify P2" in out


def test_running_the_check_again_clears_it_and_keeps_the_inputs(repo: Path) -> None:
    _proven_on_data(repo)
    (repo / "data.csv").write_text("a\n2\n")
    _ok("phase", "verify", "P2")  # no --input: the recorded inputs are hashed again

    assert [c.inputs for c in _verifications(repo)] == [["data.csv"], ["data.csv"]]
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")


def test_declared_inputs_are_hashed_and_agent_hashes_are_ignored(repo: Path) -> None:
    _record(repo, _checks(inputs=["data.csv"], input_sha256={"data.csv": "0" * 64}))
    assert [c.input_sha256 for c in _verifications(repo)] == [{}, {}]

    _ok("phase", "verify", "P2")

    assert all(c.input_sha256["data.csv"] != "0" * 64 for c in _verifications(repo))
    _ok("phase", "review", "P2")


def test_declared_input_that_was_never_there_cannot_prove(repo: Path) -> None:
    _record(repo, _checks(inputs=["nowhere.csv"]))
    _ok("phase", "verify", "P2")

    assert "nowhere.csv" in _fails("phase", "review", "P2")


@pytest.mark.parametrize("bad", ["nowhere.csv", "../outside.csv", "/etc/hosts", "."])
def test_bad_input_is_refused_before_anything_runs(repo: Path, bad: str) -> None:
    (repo.parent / "outside.csv").write_text("x\n")
    _record(repo, _checks())

    out = _fails("phase", "verify", "P2", "--input", bad)

    assert bad in out
    assert not any(c.ran for c in _verifications(repo))


@pytest.mark.parametrize("bad", ["../outside.csv", "/etc/hosts"])
def test_a_declared_input_outside_the_goal_folder_is_not_recorded(repo: Path, bad: str) -> None:
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": _checks(inputs=[bad])}))

    assert bad in _fails("phase", "evidence", "P2", "--file", str(path))
    assert next(p for p in load_active_snapshot(repo).phases if p.phase_id == "P2").evidence is None


def test_an_input_that_cannot_be_read_is_stale_not_a_crash(repo: Path, monkeypatch) -> None:
    _proven_on_data(repo)

    def refuse(path: Path) -> str:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(proof_inputs, "file_sha256", refuse)

    assert "could not be read" in _fails("phase", "review", "P2")
    _ok("phase", "verify", "P2")  # records no hash for it, and does not crash


def test_a_nul_in_an_input_path_is_an_error_not_a_crash(repo: Path) -> None:
    _record(repo, _checks())

    result = runner.invoke(app, ["phase", "verify", "P2", "--input", "a\x00b.csv"])

    assert result.exit_code == 1 and not isinstance(result.exception, ValueError)
    assert "cannot be read" in result.output


# What Python 3.12 raises where 3.15 returns False (G8): a folder with no permission, a
# symlink loop, a name too long. Each is patched in here, so the test holds on any Python.
_UNREADABLE = {
    "no permission": ("exists", PermissionError(13, "Permission denied")),
    "symlink loop": ("resolve", RuntimeError("Symlink loop from 'data.csv'")),
    "name too long": ("exists", OSError(63, "File name too long")),
}


@pytest.mark.parametrize("method, error", _UNREADABLE.values(), ids=_UNREADABLE.keys())
def test_an_input_python_cannot_look_at_is_stale_not_a_crash(
    repo: Path, monkeypatch, method: str, error: Exception
) -> None:
    _proven_on_data(repo)
    real = getattr(Path, method)

    def fails_on_data(self: Path, *args, **kwargs):
        if self.name == "data.csv":
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, fails_on_data)

    out = _fails("phase", "review", "P2")

    assert "data.csv" in out and "cannot be read" in out
    assert "cannot be read" in _fails("phase", "verify", "P2", "--input", "data.csv")


def test_verify_warns_of_each_check_the_review_will_not_count(repo: Path) -> None:
    good, missing = _checks()
    _record(repo, [good, {**missing, "inputs": ["nope.csv"]}])

    out = _ok("phase", "verify", "P2")  # both commands passed, so the exit code stays

    first, second = _verifications(repo)
    assert second.ran and second.passed  # recorded as before
    (line,) = [line for line in out.splitlines() if "will not count" in line]
    assert line.strip() == (
        f"{second.verification_id}: input `nope.csv` is missing, "
        "so the review will not count this check."
    )
    assert "then run `goals phase verify P2` again" in out


def test_verify_warns_of_an_input_it_cannot_open(repo: Path) -> None:
    _record(repo, _checks(inputs=["data.csv"]))
    (repo / "data.csv").chmod(0o000)
    try:
        if os.access(repo / "data.csv", os.R_OK):
            pytest.skip("this user can open a file without permission")

        out = _ok("phase", "verify", "P2")

        assert out.count("input `data.csv` could not be read, so the review will not count") == 2
    finally:
        (repo / "data.csv").chmod(0o600)


def test_the_verify_warning_shows_what_an_agent_wrote_as_escapes(repo: Path) -> None:
    first, second = _checks(inputs=["no\x1b[2K\r.csv"])
    _record(repo, [first, {**second, "verification_id": "V\x1b[2K\r"}])

    out = _ok("phase", "verify", "P2")

    lines = [line for line in out.split("\n") if "will not count" in line]
    assert len(lines) == 2 and not any("\x1b" in line or "\r" in line for line in lines)
    assert all(r"input `no\x1b[2K\r.csv` is missing" in line for line in lines)
    assert lines[1].strip().startswith(r"V\x1b[2K\r: ")


def test_inputs_are_only_tracked_for_auto_checks(repo: Path) -> None:
    path = repo / "evidence.json"
    check = {"covers": "P2.C1", "kind": "manual", "rationale": "looked", "inputs": ["data.csv"]}
    path.write_text(json.dumps({"verifications": [check]}))

    assert "auto" in _fails("phase", "evidence", "P2", "--file", str(path))


def test_stale_check_no_longer_falsifies_an_assumption(repo: Path) -> None:
    _ok("assess", "assume", "the data has a header", "--depends", "--phase", "P2", "--id", "A-hdr")
    _record(
        repo,
        [*_checks(), {"covers": "A-hdr", "kind": "auto", "command": "grep -q '^a' data.csv"}],
    )
    _ok("phase", "verify", "P2", "--input", "data.csv")
    (repo / "data.csv").write_text("b\n2\n")

    assert "needs an auto falsifier" in _fails("phase", "review", "P2")


def test_accepted_phase_with_a_changed_input_shows_in_the_issues(repo: Path) -> None:
    _proven_on_data(repo)
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")
    assert not [
        i for i in analyze_goal_issues(load_active_snapshot(repo)).issues if "stale" in i.summary
    ]
    (repo / "data.csv").write_text("a\n2\n")

    stale = [
        i for i in analyze_goal_issues(load_active_snapshot(repo)).issues if "stale" in i.summary
    ]

    assert len(stale) == 1 and "goals phase verify P2" in stale[0].suggested_action


# ---- Goals' own records are not inputs: Goals rewrites them, so a proof on one is stale at once

GOALS_OWN = [
    "{goal}/goal.json", "{goal}/events.jsonl", "{goal}/dashboard.html", "{goal}/HANDOFF.md",
    ".goals/goal-state.json", ".goals/GOAL.md",
    "x/../.goals/goal.md",  # another spelling of the same file
]


def _goal_folder(repo: Path) -> str:
    return f".agent-workflow/goals/{load_active_snapshot(repo).goal_id}"


@pytest.mark.parametrize("name", GOALS_OWN)
def test_evidence_refuses_a_file_goals_rewrites_as_an_input(repo: Path, name: str) -> None:
    raw = name.format(goal=_goal_folder(repo))
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": _checks(inputs=[raw])}))

    out = _fails("phase", "evidence", "P2", "--file", str(path))

    assert raw in out and "Goals rewrites" in out and "Leave it out" in out
    assert next(p for p in load_active_snapshot(repo).phases if p.phase_id == "P2").evidence is None


@pytest.mark.parametrize("name", GOALS_OWN)
def test_verify_refuses_a_file_goals_rewrites_as_an_input(repo: Path, name: str) -> None:
    raw = name.format(goal=_goal_folder(repo))
    _record(repo, _checks())

    out = _fails("phase", "verify", "P2", "--input", raw)

    assert raw in out and "Goals rewrites" in out
    assert not any(check.ran for check in _verifications(repo))


def test_verify_refuses_one_that_evidence_already_holds(repo: Path) -> None:
    # Evidence recorded by a Goals that did not refuse it yet.
    raw = f"{_goal_folder(repo)}/goal.json"
    evidence = Evidence.model_validate({"verifications": _checks(inputs=[raw])})
    append_event(repo, Event(
        goal_id=load_active_snapshot(repo).goal_id, event_type=EventType.PHASE_EVIDENCE,
        payload={"phase_id": "P2", "evidence": evidence.model_dump()}))

    out = _fails("phase", "verify", "P2")

    assert raw in out and "record the evidence again" in out
    assert not any(check.ran for check in _verifications(repo))


@pytest.mark.parametrize("name", ["PLAN.md", "REVIEW.md"])
def test_a_document_the_agent_writes_in_the_goal_folder_can_be_an_input(
    repo: Path, name: str
) -> None:
    raw = f"{_goal_folder(repo)}/{name}"
    (repo / raw).write_text("## Risks and limits\n")
    _record(repo, _checks(inputs=[raw]))

    _ok("phase", "verify", "P2")
    _ok("phase", "review", "P2")
    _ok("phase", "accept", "P2")


def test_a_review_hashes_each_input_once(repo: Path, monkeypatch) -> None:
    _proven_on_data(repo)  # two checks, each reading data.csv
    hashed: list[Path] = []
    real = proof_inputs.file_sha256
    monkeypatch.setattr(
        proof_inputs, "file_sha256", lambda path: hashed.append(path) or real(path)
    )
    phase = next(p for p in load_active_snapshot(repo).phases if p.phase_id == "P2")

    assert review_phase(phase, worktree=repo).verdict == "pass"
    assert len(hashed) == 2
