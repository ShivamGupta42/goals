"""One executor runs every command the engine runs: checks, preconditions and reruns.

PR #92 added two command paths (a goal's preconditions and the rerun of recorded checks)
on its own ``run_check``; main's ``_run_check`` holds the protections: the unattended
refused list, a timeout that stops the whole process tree, and output that is not valid
text. These tests hold the new paths to them, and hold every Goals command that runs
checks back from running inside one (``GOALS_IN_CHECK``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from goals import runtime
from goals.cli import app
from goals.models import Event, EventType
from goals.runtime import IN_CHECK_ENV, active_goal_dir, append_event, create_goal
from goals.runtime import load_active_snapshot
from goals.storage import EventStore
from goals.workflows import check_workflow

runner = CliRunner()

CRITERIA = {"P1": 3, "P2": 2, "P3": 3, "P4": 3}
PLAIN = "test -f README.md"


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
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    create_goal("answer it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def goals_on_path(tmp_path: Path, monkeypatch) -> Path:
    """A `goals` on PATH that runs this checkout, with a short per-check timeout.

    The short timeout only bounds a failure: with the marker the nested command refuses
    at once, and without it the recursion would go on until the outer timeout.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "goals"
    shim.write_text(
        f"#!{sys.executable}\n"
        "import goals.runtime as r\n"
        "r.CHECK_TIMEOUT_SECONDS = 4\n"
        "from goals.cli import app\n"
        "app()\n"
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return shim


def _ok(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _fails(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 1, result.output
    return result.output


def _record(repo: Path, phase_id: str, command: str) -> None:
    checks = [
        {"covers": f"{phase_id}.C{n}", "kind": "auto", "command": command}
        for n in range(1, CRITERIA[phase_id] + 1)
    ]
    path = repo / "evidence.json"
    path.write_text(json.dumps({"verifications": checks}))
    _ok("phase", "evidence", phase_id, "--file", str(path))


def _accept(repo: Path, phase_id: str, command: str = PLAIN) -> None:
    _record(repo, phase_id, command)
    _ok("phase", "verify", phase_id)
    _ok("phase", "review", phase_id)
    _ok("phase", "accept", phase_id)


def _phase(phase_id: str):
    return next(p for p in load_active_snapshot(Path.cwd()).phases if p.phase_id == phase_id)


def _event_lines(event_type: EventType) -> list[str]:
    path = active_goal_dir(Path.cwd()) / "events.jsonl"
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event_type"] == event_type.value
    ]


def _count(event_type: EventType) -> int:
    events = EventStore(active_goal_dir(Path.cwd())).read_events()
    return sum(event.event_type == event_type for event in events)


def _precondition(command: str, question: str = "can it be decided here?") -> None:
    _ok("assess", "precondition", command, "--for", question)


# --- the unattended refused list ------------------------------------------- #
def test_an_unattended_precondition_with_curl_is_refused_and_never_runs(
    repo: Path, monkeypatch
) -> None:
    # If it ran, the mark would be left before curl is reached.
    _precondition("touch ran.flag; curl --version >/dev/null", "is the source online?")
    _record(repo, "P2", PLAIN)
    _ok("phase", "verify", "P2")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _fails("phase", "review", "P2")

    assert not (repo / "ran.flag").exists()
    assert "cannot decide here: is the source online?" in out
    assert "an unattended run refuses it" in out and "in a watched session" in out
    assert "gave no exit code" not in out
    result = _phase("P2").precondition_results[0]
    assert (result.passed, result.exit_code) == (False, None)
    # The refusal is the output: only its hash is kept, never the text or the command.
    (line,) = _event_lines(EventType.PRECONDITIONS_CHECKED)
    assert "refused" not in line and "curl" not in line
    assert result.output_sha256 == runtime.text_sha256(
        "refused: curl is not allowed in an unattended run"
    )


def test_an_unattended_finish_names_a_refused_precondition(repo: Path, monkeypatch) -> None:
    _precondition("test -f README.md || curl --version", "is the source online?")
    for phase_id in ("P1", "P2", "P3"):
        _accept(repo, phase_id)
    _record(repo, "P4", PLAIN)
    _ok("phase", "verify", "P4")
    _ok("phase", "review", "P4")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _fails("phase", "accept", "P4")

    assert "would finish the goal" in out and "is the source online?" in out
    assert "an unattended run refuses it" in out
    assert "Finish the goal in a watched session" in out
    assert "gave no exit code" not in out


def test_an_unattended_rerun_of_a_recorded_git_push_is_refused(repo: Path, monkeypatch) -> None:
    remote = repo.parent / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    push = "echo x >> pushes.log && git push -q origin feature"
    _accept(repo, "P1", push)  # watched: the push is allowed
    pushes = (repo / "pushes.log").read_text()
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    report = runtime.rerun_checks(repo)

    assert (repo / "pushes.log").read_text() == pushes  # it did not run again
    # Refused is not rechecked, never a failure: the accepted phase keeps its proof (M2).
    assert report.results == [] and report.failed == []
    assert [check.phase_id for check in report.refused] == ["P1"] * CRITERIA["P1"]
    assert report.refused == report.not_rechecked
    assert _phase("P1").status == "accepted"
    (line,) = _event_lines(EventType.CHECKS_RERUN)
    assert "git push" not in line and "pushes.log" not in line
    assert len(json.loads(line)["payload"]["refused"]) == CRITERIA["P1"]


def test_a_refused_recheck_blocks_finishing_and_says_why(repo: Path, monkeypatch) -> None:
    _accept(repo, "P1", "test -f README.md || curl --version")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    report = check_workflow(repo, rerun=True)

    (finding,) = report.rerun_open
    assert "an unattended run refuses" in finding.message
    assert "time cap" not in finding.message
    assert f"P1/{_phase('P1').evidence.verifications[0].verification_id}" in finding.message
    assert not report.passed
    assert _phase("P1").status == "accepted"


# --- a timeout stops the whole tree ---------------------------------------- #
def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_rerun_that_times_out_kills_what_its_check_started(repo: Path, monkeypatch) -> None:
    script = repo / "check.sh"
    # Fast while verified; once `slow` exists it leaves a child behind and hangs.
    script.write_text(
        "#!/bin/sh\n"
        "test -f slow || exit 0\n"
        "sleep 30 >/dev/null 2>&1 &\n"
        "echo $! > child.pid\n"
        "exec sleep 30\n"
    )
    script.chmod(0o755)
    _accept(repo, "P1", "./check.sh")
    (repo / "slow").write_text("")
    monkeypatch.setattr(runtime, "CHECK_TIMEOUT_SECONDS", 2)

    started = time.monotonic()
    report = runtime.rerun_checks(repo)

    assert time.monotonic() - started < 20
    assert report.failed and report.results[0].exit_code is None
    child = int((repo / "child.pid").read_text())
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    alive = _alive(child)
    if alive:
        os.kill(child, 9)
    assert not alive, "the check's child outlived the timeout"


# --- output that is not valid text ---------------------------------------- #
INVALID = "printf '\\377\\376' && test -f README.md"


def test_a_precondition_with_invalid_bytes_in_its_output_does_not_crash(repo: Path) -> None:
    _precondition(INVALID)
    _record(repo, "P2", PLAIN)
    _ok("phase", "verify", "P2")

    _ok("phase", "review", "P2")

    assert [r.passed for r in _phase("P2").precondition_results] == [True]


def test_a_rerun_with_invalid_bytes_in_its_output_does_not_crash(repo: Path) -> None:
    _accept(repo, "P1", INVALID)

    report = runtime.rerun_checks(repo)

    assert report.results and not report.failed


# --- duplicate verification ids -------------------------------------------- #
def test_evidence_that_repeats_a_verification_id_is_still_refused(repo: Path) -> None:
    path = repo / "evidence.json"
    checks = [
        {"verification_id": "V-dup", "covers": "P1.C1", "kind": "auto", "command": "false"},
        {"verification_id": "V-dup", "covers": "P1.C2", "kind": "auto", "command": PLAIN},
    ]
    path.write_text(json.dumps({"verifications": checks}))

    out = _fails("phase", "evidence", "P1", "--file", str(path))

    assert "repeats these verification ids: V-dup" in out
    assert _phase("P1").evidence is None


def test_an_old_log_with_two_results_under_one_id_shows_the_failure(repo: Path) -> None:
    # An older log that repeats an id, verified by a Goals that names the evidence it used.
    _record(repo, "P1", PLAIN)
    phase = _phase("P1")
    vid = phase.evidence.verifications[0].verification_id
    results = [
        {"verification_id": vid, "ran": True, "passed": False, "exit_code": 1},
        {"verification_id": vid, "ran": True, "passed": True, "exit_code": 0},
    ]
    append_event(
        repo,
        Event(
            goal_id=load_active_snapshot(repo).goal_id,
            event_type=EventType.PHASE_VERIFIED,
            payload={
                "phase_id": "P1",
                "proof_revision": phase.proof_revision,
                "verifications": results,
            },
        ),
    )

    replayed = next(v for v in _phase("P1").evidence.verifications if v.verification_id == vid)
    assert (replayed.ran, replayed.passed, replayed.exit_code) == (True, False, 1)


# --- what a rerun keeps ---------------------------------------------------- #
def test_a_rerun_event_holds_no_output_or_command_text(repo: Path) -> None:
    command = "test -f README.md && printf 'PRINTED-%s' RERUN-ONLY"
    _accept(repo, "P1", command)

    runtime.rerun_checks(repo)

    (line,) = _event_lines(EventType.CHECKS_RERUN)
    assert "PRINTED-RERUN-ONLY" not in line and command not in line
    assert "README.md" not in line


# --- no Goals command that runs checks runs inside one --------------------- #
@pytest.mark.parametrize(
    "args",
    [
        ["phase", "verify", "P1"],
        ["phase", "review", "P1"],
        ["phase", "accept", "P1"],
        ["finish"],
        ["check", "--rerun"],
    ],
    ids=["verify", "review", "accept", "finish", "check-rerun"],
)
def test_a_command_that_runs_checks_refuses_inside_a_check(
    repo: Path, monkeypatch, args: list[str]
) -> None:
    _record(repo, "P1", PLAIN)
    before = len(EventStore(active_goal_dir(repo)).read_events())
    monkeypatch.setenv(IN_CHECK_ENV, "1")

    result = runner.invoke(app, args)

    assert result.exit_code == 1, result.output
    assert "inside a check or precondition" in result.output
    assert len(EventStore(active_goal_dir(repo)).read_events()) == before


def test_a_plain_check_still_runs_inside_a_check(repo: Path, monkeypatch) -> None:
    # Recorded checks often read the goal with `goals check`: only --rerun runs commands.
    monkeypatch.setenv(IN_CHECK_ENV, "1")

    _ok("check")


def test_every_command_the_executor_starts_carries_the_marker(repo: Path) -> None:
    run = runtime.run_check(f'test "${IN_CHECK_ENV}" = 1', repo)

    assert run["passed"], run


def test_a_check_that_calls_verify_is_refused_at_once(repo: Path, goals_on_path: Path) -> None:
    _record(repo, "P1", "goals phase verify P1")

    started = time.monotonic()
    results = runtime.verify_phase(repo, "P1", timeout=30)

    assert time.monotonic() - started < 25  # not one check ran into its timeout
    assert [(r["ran"], r["passed"], r["exit_code"]) for r in results] == [(True, False, 1)] * 3
    assert all("inside a check or precondition" in r["output_excerpt"] for r in results)
    assert _count(EventType.PHASE_VERIFIED) == 1  # only the outer one


def test_a_check_that_calls_review_uses_no_review_attempt(
    repo: Path, goals_on_path: Path
) -> None:
    _record(repo, "P1", "goals phase review P1")

    results = runtime.verify_phase(repo, "P1", timeout=30)

    assert all("inside a check or precondition" in r["output_excerpt"] for r in results)
    assert _count(EventType.PHASE_REVIEWED) == 0


def test_a_precondition_that_calls_review_is_refused_at_once(
    repo: Path, goals_on_path: Path, monkeypatch
) -> None:
    _precondition("goals phase review P2")
    _record(repo, "P2", PLAIN)
    _ok("phase", "verify", "P2")
    monkeypatch.setattr(runtime, "CHECK_TIMEOUT_SECONDS", 30)

    started = time.monotonic()
    out = _fails("phase", "review", "P2")

    assert time.monotonic() - started < 25
    assert "failed with exit code 1" in out  # refused, not timed out
    assert _count(EventType.PHASE_REVIEWED) == 1  # the outer review only
    assert _count(EventType.PRECONDITIONS_CHECKED) == 1


# --- the unattended screen fails closed on what bash reads otherwise than sh --------------- #
# Preconditions run under bash, and on macOS /bin/sh is bash, but the screen models POSIX sh.
BASH_FORMS = [
    "test -f README.md || $'git' push",
    "test -f README.md || {git,push}",
    "echo $'\\'' ; git push #'",
]


@pytest.mark.parametrize(
    "command",
    [
        *BASH_FORMS,
        'test -f x || $"git" push',
        "test -f x || {g,}it push",
        "test -f x || echo {1..3}",
        "test -f x || {'git',push}",
        "test -f x || {$(echo git),push}",
        "coproc git push",
        "[[ -f README.md ]]",
        "if [[ -f x ]]; then ls; fi",
        "diff <(ls) <(ls)",
        "tee >(cat) </dev/null",
        "case x in x) ls ;& y) ls ;; esac",
        "case x in x) ls ;;& esac",
        "ls |& cat",
        "ls &>/dev/null",
    ],
)
def test_a_form_only_bash_reads_counts_as_unreadable(command: str) -> None:
    with pytest.raises(ValueError):
        runtime._refused_prefix(command)


@pytest.mark.parametrize(
    "command",
    [
        # bash forms in a here-document body a shell runs
        *(f"cat <<'EOF' | bash\n{form}\nEOF" for form in BASH_FORMS),
        "cat <<EOF | sh\ncoproc git push\nEOF",
        # command words bash reads otherwise, and a function that hides its body
        "function f { git push; }; f",
        "f() { git push; }; f",
        "f () { git push; }; f",
        "f() ( git push ); f",
        "f()(git push); f",
        "f ( ) { git push; }; f",
        "cat <<'EOF' | bash\n{git ,push}\nEOF",
        "cat <<'EOF' | bash\n{{git,push}}\nEOF",
        "builtin command git push",
        "select x in a; do git push; done",
    ],
)
def test_more_forms_only_bash_reads_count_as_unreadable(command: str) -> None:
    with pytest.raises(ValueError):
        runtime._refused_prefix(command)


@pytest.mark.parametrize(
    "command",
    [
        "git rev-parse @{u}",
        "{ ls; }",
        "find . -exec ls {} \\;",
        "echo '{git,push}' \"$'x'\"",
        "ls 2>&1 >/dev/null",
        "case x in x) ls ;; esac",
        "test -f a || test -f b",
        "cat <<'EOF' | sh\nls && env A=1 true\nEOF",
    ],
)
def test_a_form_both_shells_read_alike_is_still_judged(command: str) -> None:
    assert runtime._refused_prefix(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "f(\\\n)(git push); f",
        "$\\\n'git' push",
        "cat <\\\n(git push)",
        "pytest \\\n-q",
        "echo 'a\\\nb'",  # even inside quotes: one line always works
    ],
)
def test_unattended_any_backslash_newline_is_refused(monkeypatch, command: str) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    refusal = runtime.check_refusal(command)

    assert refusal.startswith("refused: the command cannot be read") and "one line" in refusal


def test_unattended_a_continuation_made_by_dequoting_a_script_is_refused(monkeypatch) -> None:
    # No backslash-newline in the text: the backslash ends one quoted part and the newline
    # is the next one. `bash -c` gets them joined, as `f(\<newline>)(git push); f`.
    command = "bash -c 'f(\\'\"\n\"')(git push); f'"
    assert "\\\n" not in command
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    assert runtime.check_refusal(command).startswith("refused: the command cannot be read")
    with pytest.raises(ValueError):
        runtime._refused_prefix(command)


def test_unattended_the_same_command_on_one_line_is_judged(monkeypatch) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    assert runtime.check_refusal("pytest -q") == ""


def test_unattended_a_continued_check_is_not_run(repo: Path, monkeypatch) -> None:
    _record(repo, "P1", "touch ran.flag; test -f \\\nREADME.md")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    results = runtime.verify_phase(repo, "P1")

    assert {(r["ran"], r["passed"]) for r in results} == {(False, False)}
    assert not (repo / "ran.flag").exists()


@pytest.mark.parametrize("command", BASH_FORMS)
def test_unattended_a_bash_form_is_refused_as_a_verify_check(
    repo: Path, monkeypatch, command: str
) -> None:
    _record(repo, "P1", f"touch ran.flag; {command}")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    results = runtime.verify_phase(repo, "P1")

    assert {(r["ran"], r["passed"]) for r in results} == {(False, False)}
    assert results[0]["output_excerpt"].startswith("refused: the command cannot be read")
    assert not (repo / "ran.flag").exists()


@pytest.mark.parametrize("command", BASH_FORMS)
def test_unattended_a_bash_form_is_refused_as_a_precondition(
    repo: Path, monkeypatch, command: str
) -> None:
    _precondition(f"touch ran.flag; test -f README.md && {command}")
    _record(repo, "P2", PLAIN)
    _ok("phase", "verify", "P2")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    out = _fails("phase", "review", "P2")

    assert "cannot decide here" in out and "an unattended run refuses it" in out
    assert not (repo / "ran.flag").exists()


@pytest.mark.parametrize("command", BASH_FORMS[:2])  # the third cannot pass when watched
def test_unattended_a_bash_form_is_refused_in_a_rerun(
    repo: Path, monkeypatch, command: str
) -> None:
    _accept(repo, "P1", command)  # watched: it passes on its first part
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    report = runtime.rerun_checks(repo)

    assert report.results == [] and len(report.refused) == CRITERIA["P1"]
    assert _phase("P1").status == "accepted"


def test_unattended_a_plain_precondition_still_runs(repo: Path, monkeypatch) -> None:
    _precondition("cat README.md | head -1")
    _record(repo, "P2", PLAIN)
    _ok("phase", "verify", "P2")
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    _ok("phase", "review", "P2")

    assert [r.passed for r in _phase("P2").precondition_results] == [True]
