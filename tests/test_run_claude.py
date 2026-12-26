"""Tests for goals.run_claude: the Claude Code agent of an unattended run. No model is called.

`claude` is a small script in a temp folder that notes how it was started and prints
stream-json records shaped like a real session's (made up here, not copied from one).
Four tests drive the real loop with it: a stop asked for while a step runs, a session
left running by a loop that was killed hard, and a step whose plugin is missing.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from goals import run_claude
from goals.run_claude import (
    claude_agent,
    step_outcome,
    stop_leftover_session,
    stop_leftover_sessions,
)
from goals.run_loop import LEDGER_NAME, RUNS_FOLDER, StepRequest, run_loop
from goals.runner import claude
from goals.runner.decide import StepOutcome
from goals.runner.ledger import (
    Caps,
    Ledger,
    close_step,
    load_ledger,
    save_ledger,
    start_step,
)
from goals.runner.stop import STOP_NAME
from goals.runtime import create_goal

STOPPED, CAP_HIT, ERROR = 130, 3, 5
#: The folder holding the `goals` package, for the child process.
SRC = Path(run_claude.__file__).resolve().parents[1]
SESSION = "3f2c9a4e-7b1d-4c8e-9a05-6e1f2d3c4b5a"
#: What Claude Code says when it is not logged in: the `result` text of an error record.
LOGIN = "Not logged in \u00b7 Please run /login"


# --- Records shaped like a real session's ---------------------------------------------------


def hook(event: str, outcome: str = "success") -> list[dict]:
    return [{"type": "system", "subtype": "hook_started", "hook_event": event,
             "hook_name": f"{event}:startup", "hook_id": "h-1", "session_id": SESSION},
            {"type": "system", "subtype": "hook_response", "hook_event": event,
             "hook_name": f"{event}:startup", "hook_id": "h-1", "outcome": outcome,
             "exit_code": 0, "output": "", "stdout": "", "stderr": "", "session_id": SESSION}]


def init(plugin_dir: Path | str | None, **changes) -> dict:
    """A start record; `plugin_dir` None lists only a made-up other plugin."""
    plugins = [{"name": "made-up-tool", "path": "/nowhere", "source": "made-up-tool@x",
                "version": None}]
    if plugin_dir is not None:
        plugins.append({"name": "goals", "path": str(plugin_dir), "source": "goals@inline",
                        "version": "9.9.9"})
    return {"type": "system", "subtype": "init", "session_id": SESSION, "model": "m-small",
            "plugins": plugins, **changes}


def result(**changes) -> dict:
    return {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.04,
            "session_id": SESSION,
            "usage": {"input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 30,
                      "cache_read_input_tokens": 40},
            "modelUsage": {"m-small": {"inputTokens": 10, "outputTokens": 20,
                                       "cacheCreationInputTokens": 30,
                                       "cacheReadInputTokens": 40, "costUSD": 0.04}},
            **changes}


def healthy(plugin_dir: Path) -> list[dict]:
    """A session that loads the plugin, runs its start hook and finishes."""
    return [*hook("SessionStart"), *hook("UserPromptSubmit"), init(plugin_dir),
            {"type": "assistant", "message": {"content": []}}, *hook("Stop"), result()]


# --- A stand-in `claude` ---------------------------------------------------------------------

FAKE = '''#!{python}
import json, os, signal, sys, time
from pathlib import Path

Path({called!r}).write_text(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(),
                                        "env": dict(os.environ)}}))
ended = Path({ended!r})


def on_signal(signum, frame):
    ended.write_text(signal.Signals(signum).name)
    if signum == signal.SIGINT:
        for line in {on_stop!r}:
            print(json.dumps(line), flush=True)
    sys.exit(0)


for name in ("SIGINT", "SIGTERM"):
    signal.signal(getattr(signal, name), on_signal)
for line in {lines!r}:
    print(json.dumps(line), flush=True)
    time.sleep({pause!r})
stop_file = {stop_file!r}
if stop_file:  # ask the run to stop, as a person would from another terminal
    Path(stop_file).write_text("{{}}")
if {hang!r}:
    time.sleep(60)
sys.exit({exit_code})
'''


def fake_claude(folder: Path, lines: list[dict], *, hang: bool = False, exit_code: int = 0,
                on_stop: list[dict] = (), stop_file: Path | None = None,
                pause: float = 0) -> Path:
    script = folder / "bin" / "claude"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(FAKE.format(python=sys.executable, called=str(folder / "called.json"),
                                  ended=str(folder / "ended-by"), lines=lines, hang=hang,
                                  exit_code=exit_code, on_stop=list(on_stop), pause=pause,
                                  stop_file=str(stop_file) if stop_file else ""),
                      encoding="utf-8")  # Python reads a script as UTF-8, whatever the locale
    script.chmod(0o755)
    return script


def called(folder: Path) -> dict | None:
    path = folder / "called.json"
    return json.loads(path.read_text()) if path.exists() else None


def agent_for(tmp_path: Path, program: Path, **changes):
    options = dict(model="m-small", allowed_tools=["Read", "Bash(goals:*)"], denied_tools=[],
                   base_env={"PATH": "/usr/bin:/bin"}, plugin_dir=tmp_path / "plugin",
                   add_dir=tmp_path / "extra", claude_bin=str(program), poll_seconds=0.1)
    options.update(changes)
    return claude_agent(**options)


def step_request(tmp_path: Path, **changes) -> StepRequest:
    log_folder = tmp_path / "step-0001"
    log_folder.mkdir(exist_ok=True)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    fields = dict(number=1, prompt="/goals:next", folder=work, session_id=SESSION,
                  allotment_usd=1.0, allotment_tokens=None, seconds=60.0, log_folder=log_folder,
                  env={"GOALS_RUNNER_STEP": "1", "GOALS_IN_RUN": "1", "GOALS_UNATTENDED": "1"})
    fields.update(changes)
    return StepRequest(**fields)


# --- The session it starts -------------------------------------------------------------------


def test_a_step_starts_the_session_the_request_describes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ONLY_IN_THIS_PROCESS", "x")  # the adapter must not pass this on
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    agent = agent_for(tmp_path, claude_bin, denied_tools=["WebFetch"],
                      base_env={"PATH": "/usr/bin:/bin", "KEEP": "1", "GOALS_RUNNER_STEP": "0",
                                "GOALS_IN_RUN": "0"})
    request = step_request(tmp_path, allotment_usd=0.999, seconds=90.0)

    outcome = agent(request)

    seen = called(tmp_path)
    assert seen["argv"] == [
        "-p", "/goals:next", "--model", "m-small", "--setting-sources", "project,local",
        "--plugin-dir", str(tmp_path / "plugin"), "--add-dir", str(tmp_path / "extra"),
        "--permission-mode", "acceptEdits", "--permission-prompts", "none",
        "--max-budget-usd", "0.99", "--session-id", SESSION,
        "--allowedTools", "Read", "Bash(goals:*)", "--disallowedTools", "WebFetch",
        "--output-format", "stream-json", "--verbose", "--include-hook-events",
    ]
    assert Path(seen["cwd"]).resolve() == request.folder.resolve()
    env = seen["env"]
    assert (env["KEEP"], env["GOALS_RUNNER_STEP"], env["GOALS_UNATTENDED"]) == ("1", "1", "1")
    assert env["GOALS_IN_RUN"] == "1"  # the step's own variables win over the base ones
    assert "ONLY_IN_THIS_PROCESS" not in env
    assert claude.read_jsonl(request.log_folder / "session.jsonl")[-1]["type"] == "result"
    assert not (request.log_folder / "session.pid").exists()  # removed once it ended
    assert outcome == StepOutcome(state="ok", cost_usd=0.04, tokens=100, seconds=outcome.seconds,
                                  session_id=SESSION, detail="success")


def test_the_session_gets_every_figure_of_the_step(tmp_path: Path, monkeypatch) -> None:
    asked = []

    def run_session(session: claude.SessionRequest) -> claude.SessionResult:
        asked.append(session)
        return claude.SessionResult(state="didnt_start", session_id=None, cost_usd=None,
                                    detail="no init record (exit code 1)",
                                    ending=claude.session_ending([]))

    monkeypatch.setattr(claude, "run_session", run_session)
    stop = lambda: False  # noqa: E731 - the very function must be handed on
    request = step_request(tmp_path, seconds=123.5, allotment_usd=2.345, should_stop=stop)
    agent_for(tmp_path, tmp_path / "bin" / "claude", poll_seconds=0.7,
              denied_tools=["WebFetch"])(request)

    (session,) = asked
    assert session.timeout_seconds == 123.5
    assert session.budget_usd == 2.34
    assert (session.session_id, session.prompt, session.cwd) == (SESSION, "/goals:next",
                                                                 request.folder)
    assert session.should_stop is stop and session.poll_seconds == 0.7
    assert session.log_path == request.log_folder / "session.jsonl"
    assert session.pid_path == request.log_folder / "session.pid"
    assert (list(session.allowed_tools), list(session.disallowed_tools)) == (
        ["Read", "Bash(goals:*)"], ["WebFetch"])


def test_relative_folders_and_program_are_made_absolute_when_the_agent_is_built(
        tmp_path: Path, monkeypatch) -> None:
    fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    monkeypatch.chdir(tmp_path)
    agent = agent_for(tmp_path, Path("bin") / "claude", plugin_dir=Path("plugin"),
                      add_dir=Path("extra"))
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")  # the loop may run from another folder

    outcome = agent(step_request(tmp_path))

    argv = called(tmp_path)["argv"]  # the stand-in ran, though the folder changed
    assert argv[argv.index("--plugin-dir") + 1] == str(tmp_path / "plugin")
    assert argv[argv.index("--add-dir") + 1] == str(tmp_path / "extra")
    assert outcome.state == "ok"  # the plugin path it reported matched


def test_a_program_name_without_a_folder_is_left_for_the_path_to_find(tmp_path: Path,
                                                                       monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(claude, "run_session", lambda session: asked.append(session) or
                        claude.SessionResult(state="didnt_start", session_id=None,
                                             cost_usd=None, ending=claude.session_ending([])))
    agent_for(tmp_path, "claude")(step_request(tmp_path))
    assert asked[0].claude_bin == "claude"


def test_no_model_means_no_model_flag(tmp_path: Path) -> None:
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    agent_for(tmp_path, claude_bin, model=None)(step_request(tmp_path))
    assert "--model" not in called(tmp_path)["argv"]


BUDGETS = [
    # allotment, the budget flag; whole cents, rounded down, never up past the allotment
    (0.29, "0.29"), (0.999, "0.99"), (0.01, "0.01"), (5, "5.00"), (4.699999999999999, "4.69"),
    (12.3456, "12.34"),
]


@pytest.mark.parametrize("allotment, flag", BUDGETS, ids=[repr(row[0]) for row in BUDGETS])
def test_the_budget_is_the_allotment_rounded_down_to_whole_cents(tmp_path: Path, allotment,
                                                                 flag: str) -> None:
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    agent_for(tmp_path, claude_bin)(step_request(tmp_path, allotment_usd=allotment))
    argv = called(tmp_path)["argv"]
    assert argv[argv.index("--max-budget-usd") + 1] == flag


REFUSED = [
    # what is wrong with the request, the change, words the detail must hold
    ("no money allotment", {"allotment_usd": None}, "no money allotment"),
    ("under a cent", {"allotment_usd": 0.009}, "one cent"),
    ("zero", {"allotment_usd": 0.0}, "one cent"),
    ("not a finite number", {"allotment_usd": float("inf")}, "usable"),
    ("too large to round to cents", {"allotment_usd": 1e27}, "usable"),
    ("no clock", {"seconds": None}, "no clock"),
    ("a clock of zero", {"seconds": 0.0}, "clock"),
    ("a session id that is not a UUID", {"session_id": "S-1"}, "UUID"),
]


@pytest.mark.parametrize("name, changes, words", REFUSED, ids=[row[0] for row in REFUSED])
def test_a_step_without_a_budget_a_clock_or_a_usable_id_never_starts(
        tmp_path: Path, name: str, changes: dict, words: str) -> None:
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    outcome = agent_for(tmp_path, claude_bin)(step_request(tmp_path, **changes))
    assert called(tmp_path) is None  # no session was started
    assert (outcome.state, outcome.cost_usd, outcome.tokens, outcome.seconds) == (
        "did_not_start", 0.0, 0, 0.0)
    assert words in outcome.detail


# --- A reply: a step that resumes the session that asked -------------------------------------


def test_a_reply_step_resumes_the_asking_session_under_its_own_id(tmp_path: Path) -> None:
    # No --session-id beside --resume (that pair is unproven), and no GOALS_RUNNER_STEP, so
    # the reply hook records the words as the person's answer. Even one in the base
    # environment is taken out. GOALS_IN_RUN stays: it keeps the session from starting a run
    # of its own, and a base value cannot change it.
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    agent = agent_for(tmp_path, claude_bin, base_env={
        "PATH": "/usr/bin:/bin", "GOALS_RUNNER_STEP": "1", "GOALS_IN_RUN": "0"})
    request = step_request(tmp_path, prompt="yes, that is it", resume_session_id=SESSION,
                           env={"GOALS_IN_RUN": "1", "GOALS_UNATTENDED": "1"}, prior_usd=0.01,
                           prior_tokens=0)

    outcome = agent(request)

    seen = called(tmp_path)
    assert seen["argv"] == [
        "-p", "yes, that is it", "--model", "m-small", "--setting-sources", "project,local",
        "--plugin-dir", str(tmp_path / "plugin"), "--add-dir", str(tmp_path / "extra"),
        "--permission-mode", "acceptEdits", "--permission-prompts", "none",
        "--max-budget-usd", "1.00", "--resume", SESSION,
        "--allowedTools", "Read", "Bash(goals:*)",
        "--output-format", "stream-json", "--verbose", "--include-hook-events",
    ]
    assert "GOALS_RUNNER_STEP" not in seen["env"]
    assert (seen["env"]["GOALS_IN_RUN"], seen["env"]["GOALS_UNATTENDED"]) == ("1", "1")
    # The record gives totals since the session began; the step is charged the growth.
    assert (outcome.state, outcome.session_id) == ("ok", SESSION)
    assert outcome.cost_usd == pytest.approx(0.03) and outcome.tokens == 100


def test_a_fresh_reply_step_carries_its_note_and_its_own_new_id(tmp_path: Path) -> None:
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    agent_for(tmp_path, claude_bin)(step_request(tmp_path, prompt="use sqlite",
                                                 note="Record it, then go on."))
    argv = called(tmp_path)["argv"]
    assert argv[argv.index("--session-id") + 1] == SESSION and "--resume" not in argv
    assert argv[argv.index("--append-system-prompt") + 1] == "Record it, then go on."
    env = called(tmp_path)["env"]
    assert (env["GOALS_RUNNER_STEP"], env["GOALS_IN_RUN"]) == ("1", "1")


def test_a_reply_steps_pid_file_names_the_session_it_resumes(tmp_path: Path,
                                                             monkeypatch) -> None:
    # The pid file is how a crash in the step is cleaned up: it must name the step's id.
    asked = []
    monkeypatch.setattr(claude, "run_session", lambda session: asked.append(session) or
                        claude.SessionResult(state="didnt_start", session_id=None,
                                             cost_usd=None, ending=claude.session_ending([])))
    request = step_request(tmp_path, resume_session_id=SESSION, prior_usd=0.0, prior_tokens=0)
    agent_for(tmp_path, tmp_path / "bin" / "claude")(request)
    (session,) = asked
    assert (session.session_id, session.resume_id) == (None, SESSION)
    assert session.pid_path == request.log_folder / "session.pid"


def test_a_reply_step_resuming_another_id_than_its_own_never_starts(tmp_path: Path) -> None:
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    outcome = agent_for(tmp_path, claude_bin)(step_request(
        tmp_path, session_id=SESSION, resume_session_id="4a1b2c3d-0000-4000-8000-000000000001",
        prior_usd=0.0, prior_tokens=0))
    assert called(tmp_path) is None
    assert (outcome.state, outcome.cost_usd) == ("did_not_start", 0.0)
    assert "the step's own session id" in outcome.detail


def test_a_reply_step_whose_resume_id_is_not_a_uuid_never_starts(tmp_path: Path) -> None:
    # The id comes from the goal's log; --resume also takes a name or a search term.
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    outcome = agent_for(tmp_path, claude_bin)(step_request(
        tmp_path, session_id="latest", resume_session_id="latest", prior_usd=0.0,
        prior_tokens=0))
    assert called(tmp_path) is None
    assert (outcome.state, outcome.cost_usd, outcome.tokens) == ("did_not_start", 0.0, 0)
    assert "UUID" in outcome.detail


def test_a_claude_program_that_cannot_be_started_did_not_start_and_cost_nothing(
        tmp_path: Path) -> None:
    agent = agent_for(tmp_path, tmp_path / "no-such-claude")
    outcome = agent(step_request(tmp_path))
    assert (outcome.state, outcome.cost_usd, outcome.tokens) == ("did_not_start", 0.0, 0)
    assert outcome.detail.startswith("the session could not be run")


BAD_INPUTS = [
    ("model empty", {"model": ""}),
    ("model not text", {"model": 5}),
    ("allowed tools empty", {"allowed_tools": []}),
    ("allowed tools one string", {"allowed_tools": "Read"}),
    ("allowed tool empty", {"allowed_tools": ["Read", ""]}),
    ("allowed tool a flag", {"allowed_tools": ["Read", "--dangerously-skip-permissions"]}),
    ("allowed tool a short flag", {"allowed_tools": ["-p"]}),
    ("denied tools one string", {"denied_tools": "WebFetch"}),
    ("denied tool not text", {"denied_tools": [None]}),
    ("denied tool empty", {"denied_tools": [""]}),
    ("denied tool a flag", {"denied_tools": ["--model", "other"]}),
    ("environment not a mapping", {"base_env": ["PATH=/bin"]}),
    ("environment value not text", {"base_env": {"PATH": 1}}),
    ("claude program empty", {"claude_bin": ""}),
    ("poll zero", {"poll_seconds": 0}),
    ("poll not finite", {"poll_seconds": float("nan")}),
    ("poll a bool", {"poll_seconds": True}),
]


@pytest.mark.parametrize("name, changes", BAD_INPUTS, ids=[row[0] for row in BAD_INPUTS])
def test_the_agent_refuses_bad_inputs_when_it_is_made(tmp_path: Path, name: str,
                                                      changes: dict) -> None:
    with pytest.raises(ValueError):
        agent_for(tmp_path, tmp_path / "claude", **changes)


# --- How a session's end becomes a step's outcome --------------------------------------------

PLUGIN = Path("/checkout/goals")
STARTED = [*hook("SessionStart"), init(PLUGIN)]

OUTCOMES = [
    # name, records, session state, expected (state, cost, tokens)
    ("finished", [*STARTED, result()], "finished", ("ok", 0.04, 100)),
    ("budget hit", [*STARTED, result(subtype="error_max_budget_usd", is_error=True,
                                     total_cost_usd=1.01)],
     "budget_hit", ("budget_hit", 1.01, 100)),
    ("an error with a result record", [*STARTED, result(subtype="error_during_execution",
                                                        is_error=True)],
     "error", ("error", 0.04, 100)),
    ("an error without a result record: cost unknown", STARTED, "error", ("error", None, None)),
    ("never started, an empty log: costs nothing", [], "didnt_start",
     ("did_not_start", 0.0, 0)),
    ("never started, no session record in the log: costs nothing", [{"type": "note"}],
     "didnt_start", ("did_not_start", 0.0, 0)),
    ("never started, but a hook record shows it began: cost unknown", hook("SessionStart"),
     "didnt_start", ("did_not_start", None, None)),
    ("never started, but it answered: cost unknown", [{"type": "assistant"}], "didnt_start",
     ("did_not_start", None, None)),
    ("never started, but a result ends the log: its cost", [result(total_cost_usd=0.02)],
     "didnt_start", ("did_not_start", 0.02, 100)),
    ("the clock ran out before it started: cost unknown", [], "timed_out",
     ("did_not_start", None, None)),
    ("timed out with no result: cost unknown", STARTED, "timed_out", ("timed_out", None, None)),
    ("timed out with a result last: cost unknown, the process outlived it",
     [*STARTED, result()], "timed_out", ("timed_out", None, None)),
    ("a result, then a later turn that ended without one: cost unknown",
     [*STARTED, result(), init(PLUGIN), {"type": "assistant"}], "finished",
     ("ok", None, None)),
    ("timed out in a later turn: cost unknown",
     [*STARTED, result(), init(PLUGIN), {"type": "assistant"}], "timed_out",
     ("timed_out", None, None)),
    ("stopped before a result: cost unknown", STARTED, "stopped", ("stopped", None, None)),
    ("stopped after writing its result: cost unknown", [*STARTED, result(total_cost_usd=0.03)],
     "stopped", ("stopped", None, None)),
    ("stopped before it started: cost unknown", [], "stopped", ("stopped", None, None)),
    ("stopped beats a missing plugin", [*hook("SessionStart"), init(None)], "stopped",
     ("stopped", None, None)),
    ("tokens: the larger of usage and modelUsage",
     [*STARTED, result(usage={"input_tokens": 5}, modelUsage={"m": {"inputTokens": 7},
                                                              "n": {"outputTokens": 9}})],
     "finished", ("ok", 0.04, 16)),
    ("tokens: usage when modelUsage has none", [*STARTED, result(modelUsage={})], "finished",
     ("ok", 0.04, 100)),
    ("tokens: none reported", [*STARTED, result(usage=None, modelUsage=None)], "finished",
     ("ok", 0.04, None)),
    ("plugin missing, even though the session finished", [*hook("SessionStart"), init(None),
                                                          result()],
     "finished", ("plugin_missing", 0.04, 100)),
    ("plugin missing outranks a timeout", [*hook("SessionStart"), init(None)], "timed_out",
     ("plugin_missing", None, None)),
    ("a goals plugin from another folder", [*hook("SessionStart"), init("/other/goals"),
                                            result()],
     "finished", ("plugin_missing", 0.04, 100)),
    ("a start record that lists no plugins", [*hook("SessionStart"), {**init(PLUGIN),
                                                                     "plugins": None},
                                              result()],
     "finished", ("plugin_missing", 0.04, 100)),
    ("a later start record without the plugin", [*STARTED, result(), init(None), result()],
     "finished", ("plugin_missing", 0.04, 100)),
    ("no start hook ran", [init(PLUGIN), result()], "finished", ("hooks_missing", 0.04, 100)),
    ("only a start hook's first record", [hook("SessionStart")[0], init(PLUGIN), result()],
     "finished", ("hooks_missing", 0.04, 100)),
    ("a start hook that did not succeed", [*hook("SessionStart", "error"), init(PLUGIN),
                                           result()],
     "finished", ("hooks_missing", 0.04, 100)),
    ("one of two start hooks failed", [*hook("SessionStart"), *hook("SessionStart", "error"),
                                       init(PLUGIN), result()],
     "finished", ("hooks_missing", 0.04, 100)),
    ("other hooks do not stand in for the start hook", [*hook("UserPromptSubmit"), init(PLUGIN),
                                                        result()],
     "finished", ("hooks_missing", 0.04, 100)),
]


def session_result(records: list[dict], state: str, **changes) -> claude.SessionResult:
    end = claude.session_ending(records)
    fields = dict(state=state, session_id=end["session_id"], cost_usd=end["cost_usd"],
                  seconds=12.5, detail=f"detail of {state}", ending=end)
    fields.update(changes)
    return claude.SessionResult(**fields)


@pytest.mark.parametrize("name, records, session_state, expected", OUTCOMES,
                         ids=[row[0] for row in OUTCOMES])
def test_how_a_session_ended_becomes_the_steps_outcome(name: str, records: list[dict],
                                                       session_state: str,
                                                       expected: tuple) -> None:
    outcome = step_outcome(session_result(records, session_state, left_running=4242), PLUGIN)
    assert (outcome.state, outcome.cost_usd, outcome.tokens) == expected
    assert outcome.left_running == 4242  # whatever else the record says
    assert outcome.seconds == 12.5
    assert isinstance(outcome.detail, str) and outcome.detail


@pytest.mark.parametrize("exit_code", [-signal.SIGKILL, -signal.SIGTERM])
def test_a_session_killed_from_outside_has_an_unknown_cost(exit_code: int) -> None:
    # Its result record is the last line, but something else ended it while it ran on.
    ended = session_result([*STARTED, result()], "finished", exit_code=exit_code)
    outcome = step_outcome(ended, PLUGIN)
    assert (outcome.state, outcome.cost_usd, outcome.tokens) == ("ok", None, None)
    assert step_outcome(session_result([*STARTED, result()], "finished", exit_code=0),
                        PLUGIN).cost_usd == 0.04


def test_a_session_killed_from_outside_while_running_is_charged_in_full(tmp_path: Path) -> None:
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"), hang=True)
    pid_file = tmp_path / "step-0001" / "session.pid"

    def kill_it() -> None:
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if pid_file.exists():
            os.kill(json.loads(pid_file.read_text())["pid"], signal.SIGKILL)

    killer = threading.Thread(target=kill_it, daemon=True)
    killer.start()
    outcome = agent_for(tmp_path, claude_bin, plugin_dir=tmp_path / "plugin")(
        step_request(tmp_path, seconds=60.0))
    killer.join(timeout=30)
    assert (outcome.cost_usd, outcome.tokens) == (None, None)


@pytest.mark.parametrize("log, cost", [
    ([*hook("SessionStart"), init(PLUGIN), result()], None),  # it ran: what it spent is unknown
    ([], 0.0),  # nothing began
], ids=["a-session-ran", "nothing-began"])
def test_a_session_run_session_could_not_finish_has_an_unknown_cost(
        tmp_path: Path, monkeypatch, log: list[dict], cost) -> None:
    # Here: its record ends with a result, then removing its pid file failed.
    def run_session(session: claude.SessionRequest) -> claude.SessionResult:
        session.log_path.write_text("".join(json.dumps(line) + "\n" for line in log))
        raise PermissionError(13, "not allowed")

    monkeypatch.setattr(claude, "run_session", run_session)
    outcome = agent_for(tmp_path, tmp_path / "bin" / "claude", plugin_dir=PLUGIN)(
        step_request(tmp_path))
    assert outcome.cost_usd == cost
    assert outcome.detail.startswith("the session could not be run")


def test_a_step_is_refused_before_it_starts_when_start_times_cannot_be_read(
        tmp_path: Path, monkeypatch) -> None:
    # No usable `ps`: a session left running could not be told apart later.
    empty = tmp_path / "no-ps-here"
    empty.mkdir()
    monkeypatch.setitem(claude._PS_ENV, "PATH", str(empty))
    started, real = [], claude.run_session
    monkeypatch.setattr(claude, "run_session",
                        lambda session: started.append(session) or real(session))
    claude_bin = fake_claude(tmp_path, healthy(tmp_path / "plugin"))
    outcome = agent_for(tmp_path, claude_bin)(step_request(tmp_path))
    assert started == [] and called(tmp_path) is None  # no session was even begun
    assert (outcome.state, outcome.cost_usd, outcome.tokens) == ("did_not_start", 0.0, 0)
    assert outcome.detail.startswith("not started:") and "start time" in outcome.detail


def test_the_plugin_folder_is_compared_as_the_same_folder(tmp_path: Path) -> None:
    real = tmp_path / "plugin"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    records = [*hook("SessionStart"), init(tmp_path / "link"), result()]
    assert step_outcome(session_result(records, "finished"), real).state == "ok"


def test_the_session_id_is_the_one_the_session_reported_and_only_text() -> None:
    records = [*STARTED, result()]
    assert step_outcome(session_result(records, "finished"), PLUGIN).session_id == SESSION
    odd = session_result(records, "finished", session_id=7)
    assert step_outcome(odd, PLUGIN).session_id is None


def test_a_missing_plugin_or_hook_says_what_was_missing() -> None:
    outcome = step_outcome(session_result([*hook("SessionStart"), init(None), result()],
                                          "finished"), PLUGIN)
    assert "goals plugin" in outcome.detail and str(PLUGIN) in outcome.detail
    outcome = step_outcome(session_result([init(PLUGIN), result()], "finished"), PLUGIN)
    assert "SessionStart" in outcome.detail


# --- What a resumed session is charged ---------------------------------------------------

def turn(usage: int | None, *totals: int, **changes) -> dict:
    """A resumed session's result: `usage` for this run alone, `modelUsage` (one count per
    model) and the cost since the session began, earlier runs included."""
    return result(usage=None if usage is None else {"input_tokens": usage},
                  modelUsage={f"m{n}": {"inputTokens": count}
                              for n, count in enumerate(totals)} or None, **changes)


GROWTH = [
    # name, records, session state, the earlier totals (money, tokens), expected (cost, tokens)
    ("the growth since the earlier totals", [*STARTED, turn(60, 100)], "finished", (0.01, 40),
     (0.03, 60)),
    ("equal totals: nothing more", [*STARTED, turn(0, 100)], "finished", (0.04, 100),
     (0.0, 0)),
    ("earlier money unknown: the whole allotment", [*STARTED, turn(60, 100)], "finished",
     (None, 40), (None, 60)),
    ("earlier tokens unknown: the totals cannot be checked, so neither is known",
     [*STARTED, turn(60, 100)], "finished", (0.01, None), (None, None)),
    ("a lower total than before: the whole allotment", [*STARTED, turn(60, 100)], "finished",
     (0.05, 150), (None, None)),
    ("a lower cost total while the tokens grew: money unknown", [*STARTED, turn(60, 100)],
     "finished", (0.05, 40), (None, 60)),
    ("tokens from modelUsage, which covers the conversation; usage covers one turn",
     [*STARTED, turn(50, 90, 10)], "finished", (0.01, 40), (0.03, 60)),
    ("a turn that used more than the totals grew by: they cover this run only",
     [*STARTED, turn(500, 100)], "finished", (0.01, 40), (None, None)),
    ("no usage for the turn: the totals cannot be checked", [*STARTED, turn(None, 100)],
     "finished", (0.01, 40), (None, None)),
    ("no modelUsage: tokens unknown, even with usage", [*STARTED, turn(60)], "finished",
     (0.01, 40), (None, None)),
    ("another session id reported: neither figure can be tied to the earlier ones",
     [*hook("SessionStart"), init(PLUGIN, session_id="4a1b2c3d-0000-4000-8000-000000000001"),
      turn(60, 100)], "finished", (0.01, 40), (None, None)),
    ("timed out: unknown, as for any step", [*STARTED, turn(60, 100)], "timed_out",
     (0.01, 40), (None, None)),
    ("nothing began: nothing spent", [], "didnt_start", (0.01, 40), (0.0, 0)),
]


@pytest.mark.parametrize("name, records, session_state, prior, expected", GROWTH,
                         ids=[row[0] for row in GROWTH])
def test_a_resumed_session_is_charged_what_its_totals_grew_by(
        tmp_path: Path, monkeypatch, name: str, records: list[dict], session_state: str,
        prior: tuple, expected: tuple) -> None:
    monkeypatch.setattr(claude, "run_session", lambda session: session_result(
        records, session_state, left_running=4242))
    request = step_request(tmp_path, resume_session_id=SESSION, prior_usd=prior[0],
                           prior_tokens=prior[1])
    outcome = agent_for(tmp_path, tmp_path / "bin" / "claude", plugin_dir=PLUGIN)(request)
    cost, tokens = expected
    assert outcome.cost_usd == (cost if cost is None else pytest.approx(cost))
    assert outcome.tokens == tokens
    assert outcome.left_running == 4242


def test_a_fresh_step_is_charged_the_totals_as_reported(tmp_path: Path, monkeypatch) -> None:
    # Only a resumed step subtracts anything: a new session's totals are its own.
    records = [*STARTED, result(usage={"input_tokens": 500}, modelUsage={"m": {"inputTokens": 90}})]
    monkeypatch.setattr(claude, "run_session", lambda session: session_result(records, "finished"))
    outcome = agent_for(tmp_path, tmp_path / "bin" / "claude", plugin_dir=PLUGIN)(
        step_request(tmp_path, prior_usd=0.01, prior_tokens=40))
    assert (outcome.cost_usd, outcome.tokens) == (0.04, 500)



# --- With the real loop ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _unattended(monkeypatch) -> None:
    """The loop starts only where GOALS_UNATTENDED is set; conftest.py removes it."""
    monkeypatch.setenv("GOALS_UNATTENDED", "1")


def project(base: Path) -> Path:
    folder = base / "project"
    folder.mkdir(parents=True)
    create_goal("ship it", folder, workspace="in_place")
    return folder


def runs(folder: Path) -> Path:
    return folder / ".agent-workflow" / "goals" / "ship-it" / RUNS_FOLDER


def new_ids():
    count = iter(range(1, 1000))
    return lambda: str(uuid.UUID(int=next(count)))


def ticks():
    count = iter(range(1000))
    return lambda: f"2026-12-07T10:{next(count):02d}:00Z"


def gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@pytest.mark.parametrize("on_stop, charged", [([], 1.0), ([result(total_cost_usd=0.03)], 1.0)],
                         ids=["no-result", "even-a-result-on-stop"])
def test_a_stop_asked_for_during_a_step_stops_its_session_and_the_run(
        tmp_path: Path, on_stop: list[dict], charged: float) -> None:
    folder = project(tmp_path)
    plugin = tmp_path / "plugin"
    claude_bin = fake_claude(tmp_path, [*hook("SessionStart"), init(plugin)], hang=True,
                             on_stop=on_stop, stop_file=runs(folder) / STOP_NAME)
    agent = agent_for(tmp_path, claude_bin, plugin_dir=plugin)
    started = time.monotonic()

    result_ = run_loop(folder, agent, run_id="r1", caps=Caps(money_usd=5.0, step_minutes=5),
                       clock=ticks(), new_session_id=new_ids(), allotment_usd=1.0)

    assert time.monotonic() - started < 30  # not the stand-in's 60 s, nor the clock's 5 min
    assert (tmp_path / "ended-by").read_text() == "SIGINT"  # the gentle signal came first
    assert (result_.exit_code, result_.decision.kind) == (STOPPED, "stopped")
    saved = load_ledger(runs(folder) / "r1" / LEDGER_NAME)
    assert [r.result for r in saved.records] == ["stopped"]
    assert saved.records[0].cost_usd == charged == saved.spent_usd
    assert not (runs(folder) / STOP_NAME).exists()


def test_a_step_whose_plugin_is_missing_ends_the_run_with_exit_5(tmp_path: Path) -> None:
    folder = project(tmp_path)
    claude_bin = fake_claude(tmp_path, [*hook("SessionStart"), init(None), result()])
    agent = agent_for(tmp_path, claude_bin, plugin_dir=tmp_path / "plugin")

    result_ = run_loop(folder, agent, run_id="r1", caps=Caps(money_usd=5.0, step_minutes=5),
                       clock=ticks(), new_session_id=new_ids())

    assert result_.exit_code == ERROR
    assert "plugin_missing" in result_.decision.reason
    assert [r.result for r in result_.ledger.records] == ["plugin_missing"]
    assert result_.ledger.spent_usd == 0.04  # what it reported, not the whole allotment


@pytest.mark.parametrize("said", [
    LOGIN,
    f"{LOGIN}\nsecond line\r\x1b[0m\u2028third",
    "`Not logged in` \u00b7 Please run /login\n\x1b[2K",
], ids=["one line", "more lines", "backticks and escape codes"])
def test_a_session_that_cannot_log_in_says_so_in_the_runs_reason(tmp_path: Path,
                                                                 said: str) -> None:
    folder = project(tmp_path)
    plugin = tmp_path / "plugin"
    failed = result(is_error=True, api_error_status=None, total_cost_usd=0, result=said)
    claude_bin = fake_claude(tmp_path, [*hook("SessionStart"), init(plugin), failed], exit_code=1)
    agent = agent_for(tmp_path, claude_bin, plugin_dir=plugin)

    result_ = run_loop(folder, agent, run_id="r1", caps=Caps(money_usd=5.0, step_minutes=5),
                       clock=ticks(), new_session_id=new_ids())

    reason = f"the last step ended with 'error': success (API status None): {LOGIN}"
    assert (result_.exit_code, result_.decision.reason) == (ERROR, reason)
    assert len(result_.decision.reason.splitlines()) == 1  # one line, for the report and notify
    assert result_.ledger.records[0].detail == reason.split(": ", 1)[1]
    assert load_ledger(runs(folder) / "r1" / LEDGER_NAME).stop_reason == reason


#: A loop with the Claude Code agent, in a child process the test kills hard mid-step.
CHILD = """
import sys
import uuid
from pathlib import Path

from goals.run_claude import claude_agent
from goals.run_loop import run_loop
from goals.runner.ledger import Caps

folder, tmp = Path(sys.argv[1]), Path(sys.argv[2])
agent = claude_agent(model=None, allowed_tools=["Read"], denied_tools=[],
                     base_env={"PATH": "/usr/bin:/bin"}, plugin_dir=tmp / "plugin",
                     add_dir=tmp, claude_bin=str(tmp / "bin" / "claude"), poll_seconds=0.1)
run_loop(folder, agent, run_id="r1", caps=Caps(money_usd=2.0, step_minutes=5),
         clock=lambda: "2026-12-07T10:00:00Z", new_session_id=lambda: str(uuid.uuid4()))
"""


def test_a_session_left_running_by_a_killed_loop_is_stopped_before_its_step_is_charged(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    fake_claude(tmp_path, [*hook("SessionStart"), init(tmp_path / "plugin")], hang=True)
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(folder), str(tmp_path)],
                             env={**os.environ, "PYTHONPATH": str(SRC)})
    pid_file = runs(folder) / "r1" / "step-0001" / "session.pid"
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists():
            assert time.monotonic() < deadline, "the step's pid file never appeared"
            assert child.poll() is None, "the loop ended before its step started"
            time.sleep(0.05)
        session = json.loads(pid_file.read_text())["pid"]
        child.kill()  # the loop dies at once; its session runs on in its own group
        child.wait(timeout=30)
        os.kill(session, 0)

        stopped_before_charging = []

        def recover(step, log_folder: Path) -> str | None:
            said = stop_leftover_session(log_folder, step.session_id)
            stopped_before_charging.append(
                (gone(session, 0.5), load_ledger(runs(folder) / "r1" / LEDGER_NAME)
                 .open_step() is not None))
            return said

        steps = []
        resumed = run_loop(folder, steps.append, run_id="r1", caps=None, clock=ticks(),
                           new_session_id=new_ids(), recover=recover)
    finally:
        child.kill()
        if pid_file.exists():
            kill_group(json.loads(pid_file.read_text())["pid"])

    assert stopped_before_charging == [(True, True)]
    assert gone(session)
    assert not pid_file.exists()
    # The open step was charged all the run had left, so it ends at its cap at once.
    ledger = resumed.ledger
    assert (resumed.exit_code, steps) == (CAP_HIT, [])
    assert [r.result for r in ledger.records] == ["interrupted"]
    assert ledger.records[0].cost_usd == 2.0 == ledger.spent_usd


def test_stop_leftover_session_with_no_pid_file_does_nothing(tmp_path: Path) -> None:
    assert stop_leftover_session(tmp_path, SESSION) is None
    assert stop_leftover_sessions(tmp_path) is None


def test_a_session_left_by_one_run_is_stopped_before_another_runs_first_step(
        tmp_path: Path) -> None:
    folder = project(tmp_path)
    fake_claude(tmp_path, [*hook("SessionStart"), init(tmp_path / "plugin")], hang=True)
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(folder), str(tmp_path)],
                             env={**os.environ, "PYTHONPATH": str(SRC)})
    pid_file = runs(folder) / "r1" / "step-0001" / "session.pid"
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists():
            assert time.monotonic() < deadline, "the step's pid file never appeared"
            assert child.poll() is None, "the loop ended before its step started"
            time.sleep(0.05)
        session = json.loads(pid_file.read_text())["pid"]
        child.kill()  # run r1 dies at once; its session runs on
        child.wait(timeout=30)
        os.kill(session, 0)
        old_session_running = []

        def first_step_of_r2(request: StepRequest) -> StepOutcome:
            try:
                os.kill(session, 0)
                old_session_running.append(True)
            except ProcessLookupError:
                old_session_running.append(False)
            return StepOutcome(state="error", cost_usd=0.0, tokens=0, seconds=0.0,
                               detail="the test ends here")

        r2 = run_loop(folder, first_step_of_r2, run_id="r2", caps=Caps(money_usd=5.0),
                      clock=ticks(), new_session_id=new_ids(), cleanup=stop_leftover_sessions)
    finally:
        child.kill()
        if pid_file.exists():
            kill_group(json.loads(pid_file.read_text())["pid"])

    assert old_session_running == [False]  # stopped before r2's first step
    assert not pid_file.exists()
    assert "r1 step-0001" in r2.decision.reason and str(session) in r2.decision.reason
    assert "r1 step-0001" in r2.ledger.stop_reason  # kept in r2's own ledger


# --- The clean-up trusts a pid file only where a ledger shows a step open ---------------------

LIVE_ID, OTHER_ID = "4a1e0c9b-2d3f-4e5a-8b7c-1f0e9d8c7b6a", "5b2f1d0c-3e4a-4f6b-9c8d-2a1f0e9d8c7b"


@pytest.fixture
def signals_sent():
    """Every (group, signal) asked for while it is in place; none is sent. It puts the real
    os.killpg back itself: the autouse fixtures make monkeypatch first, so monkeypatch
    would undo it only after other fixtures have tried to clean up."""
    sent: list[tuple[int, int]] = []
    real = os.killpg
    os.killpg = lambda pgid, sig: sent.append((pgid, int(sig)))
    try:
        yield sent
    finally:
        os.killpg = real


def real_signals(sent: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return [item for item in sent if item[1] != 0]


@pytest.fixture
def live_session():
    """A live process in a group of its own, standing for a session left running."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    yield proc
    kill_group(proc.pid)
    proc.wait()


def a_run(runs_folder: Path, run_id: str, *, open_step: bool, session_id: str = LIVE_ID) -> Path:
    """A run whose ledger has one step, open or closed; gives the step's log folder."""
    ledger = start_step(Ledger(caps=Caps(money_usd=5.0)), session_id=session_id, phase_id=None,
                        started_at="t", allotment_usd=1.0)
    if not open_step:
        ledger = close_step(ledger, result="ok", cost_usd=0.1, tokens=1, seconds=1.0)
    save_ledger(ledger, runs_folder / run_id / LEDGER_NAME)
    step = runs_folder / run_id / "step-0001"
    step.mkdir()
    return step


def name_it(step: Path, proc: subprocess.Popen, session_id: str = LIVE_ID) -> Path:
    pid_file = step / "session.pid"
    claude.write_pid_file(pid_file, proc.pid, session_id)
    return pid_file


def test_the_open_steps_session_is_stopped(tmp_path: Path, live_session) -> None:
    pid_file = name_it(a_run(tmp_path, "r1", open_step=True), live_session)
    said = stop_leftover_sessions(tmp_path)
    assert said is not None and "r1 step-0001" in said and "stopped" in said
    assert live_session.wait(timeout=10) is not None
    assert not pid_file.exists()


IGNORED = [
    # name, how the pid file comes to be where it is
    ("a step the ledger shows closed", "closed"),
    ("a run with no ledger", "no ledger"),
    ("a run whose ledger cannot be loaded", "damaged ledger"),
    ("a step other than the open one", "other step"),
    ("a run folder that is a symlink", "linked run"),
    ("a ledger that is a symlink", "linked ledger"),
]


@pytest.mark.parametrize("name, how", IGNORED, ids=[row[0] for row in IGNORED])
def test_a_pid_file_no_open_step_vouches_for_is_ignored_and_named(
        tmp_path: Path, live_session, signals_sent, name: str, how: str) -> None:
    runs_folder = tmp_path / "runs"
    runs_folder.mkdir()
    if how == "linked run":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        pid_file = name_it(a_run(elsewhere, "r1", open_step=True), live_session)
        (runs_folder / "r1").symlink_to(elsewhere / "r1")
    else:
        step = a_run(runs_folder, "r1", open_step=how != "closed")
        if how == "other step":
            step = step.parent / "step-0007"
            step.mkdir()
        pid_file = name_it(step, live_session)
        if how == "no ledger":
            (runs_folder / "r1" / LEDGER_NAME).unlink()
        if how == "damaged ledger":
            (runs_folder / "r1" / LEDGER_NAME).write_text("not a ledger")
        if how == "linked ledger":  # a real ledger with that step open, reached by a link
            ledger = runs_folder / "r1" / LEDGER_NAME
            real = tmp_path / "real-ledger.json"
            ledger.rename(real)
            ledger.symlink_to(real)

    said = stop_leftover_sessions(runs_folder)

    assert said is not None and "r1" in said
    assert real_signals(signals_sent) == []
    assert live_session.poll() is None
    assert pid_file.exists()  # not touched


def test_a_runs_folder_that_is_a_symlink_stops_the_start_and_nothing_is_signalled(
        tmp_path: Path, live_session, signals_sent) -> None:
    real = tmp_path / "real-runs"
    real.mkdir()
    name_it(a_run(real, "r1", open_step=True), live_session)
    (tmp_path / "runs").symlink_to(real)
    with pytest.raises(RuntimeError):
        stop_leftover_sessions(tmp_path / "runs")
    assert real_signals(signals_sent) == []
    assert live_session.poll() is None


def test_pid_files_left_in_closed_steps_are_named_but_do_not_stop_a_start(tmp_path: Path,
                                                                          signals_sent) -> None:
    step = a_run(tmp_path, "r1", open_step=False)
    (step / "session.pid").write_text("anything at all")
    said = stop_leftover_sessions(tmp_path)  # no error: nothing open can be running
    assert said is not None and "r1 step-0001" in said and "ignored" in said
    assert signals_sent == []


REFUSED = [
    # name, what is wrong with the open step's pid file
    ("another session's id", "session id"),
    ("the pid file a symlink", "linked file"),
    ("the step folder a symlink", "linked step"),
    ("the pid file writable by others", "mode"),
    ("the pid file owned by someone else", "owner"),
    ("the pid file not a regular file", "a folder"),
]


@pytest.mark.parametrize("name, how", REFUSED, ids=[row[0] for row in REFUSED])
def test_an_open_steps_pid_file_that_fails_a_check_stops_the_start_and_nothing_is_signalled(
        tmp_path: Path, live_session, signals_sent, monkeypatch, name: str, how: str) -> None:
    # The open step is the one whose session may still run: a person must look.
    runs_folder = tmp_path / "runs"
    runs_folder.mkdir()
    step = a_run(runs_folder, "r1", open_step=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if how == "session id":
        pid_file = name_it(step, live_session, OTHER_ID)
    elif how == "linked file":
        pid_file = step / "session.pid"
        pid_file.symlink_to(name_it(elsewhere, live_session))
    elif how == "linked step":
        name_it(elsewhere, live_session)
        step.rmdir()
        step.symlink_to(elsewhere)
        pid_file = step / "session.pid"
    elif how == "mode":
        pid_file = name_it(step, live_session)
        pid_file.chmod(0o666)
    elif how == "owner":
        pid_file = name_it(step, live_session)
        real_uid = os.getuid()
        monkeypatch.setattr(run_claude.os, "getuid", lambda: real_uid + 1)
    else:
        pid_file = step / "session.pid"
        pid_file.mkdir()

    with pytest.raises(RuntimeError) as raised:
        stop_leftover_sessions(runs_folder)

    assert "r1 step-0001" in str(raised.value)
    assert real_signals(signals_sent) == []
    assert live_session.poll() is None
    assert os.path.lexists(pid_file)  # kept for the person


def test_stop_leftover_sessions_deals_with_what_it_can_then_refuses(tmp_path: Path) -> None:
    ended = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    ended.wait()
    good = a_run(tmp_path, "r1", open_step=True) / "session.pid"
    good.write_text(json.dumps({"pid": ended.pid, "pgid": ended.pid, "started": "x",
                                "session_id": LIVE_ID}))
    good.chmod(0o600)
    bad = a_run(tmp_path, "r2", open_step=True) / "session.pid"
    bad.write_text("not a pid record")
    bad.chmod(0o600)

    with pytest.raises(RuntimeError) as raised:
        stop_leftover_sessions(tmp_path)

    assert "r2 step-0001" in str(raised.value) and "r1 step-0001" in str(raised.value)
    assert not good.exists() and bad.exists()  # dealt with; kept for a person


def test_stop_leftover_session_checks_the_same_things_for_one_step(tmp_path: Path,
                                                                  live_session,
                                                                  signals_sent) -> None:
    step = a_run(tmp_path, "r1", open_step=True)
    name_it(step, live_session)
    with pytest.raises(ValueError):
        stop_leftover_session(step, OTHER_ID)  # not the session the step started
    linked = tmp_path / "linked-step"
    linked.symlink_to(step)
    with pytest.raises(ValueError):
        stop_leftover_session(linked, LIVE_ID)
    assert real_signals(signals_sent) == []
    assert live_session.poll() is None


# --- The token allotment, while the session runs ----------------------------------------------


def said(message_id: str, tokens: int, **changes) -> dict:
    """An assistant record with the fields a real one counts by: a message id and its usage."""
    return {"type": "assistant", "parent_tool_use_id": None, "session_id": SESSION,
            "message": {"id": message_id, "type": "message", "role": "assistant", "content": [],
                        "usage": {"input_tokens": 2, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": tokens - 7, "output_tokens": 5,
                                  "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                     "ephemeral_1h_input_tokens": 0},
                                  "service_tier": "standard"}},
            **changes}


def run_a_step(tmp_path: Path, lines: list[dict], *, hang: bool = False, pause: float = 0,
               **changes) -> StepOutcome:
    program = fake_claude(tmp_path, lines, hang=hang, pause=pause)
    agent = agent_for(tmp_path, program, plugin_dir=PLUGIN, poll_seconds=0.05)
    return agent(step_request(tmp_path, **changes))


def over_allotment(used: int, allotment: int) -> str:
    return (f"stopped at its token allotment: the session had used {used} tokens, and the "
            f"step's allotment was {allotment}")


def test_a_session_that_reaches_its_token_allotment_is_stopped_and_the_step_says_why(
        tmp_path: Path) -> None:
    started = time.monotonic()
    outcome = run_a_step(tmp_path, [*STARTED, said("a", 60),
                                    said("b", 60, parent_tool_use_id="toolu_1")],  # a helper's
                         hang=True, allotment_tokens=100)

    assert time.monotonic() - started < 20  # not the stand-in's 60 s, nor the 60 s clock
    assert (tmp_path / "ended-by").read_text() == "SIGINT"
    assert (outcome.state, outcome.detail) == ("tokens_hit", over_allotment(120, 100))
    assert (outcome.cost_usd, outcome.tokens) == (None, None)  # charged as a cut-off step is


def test_the_count_is_taken_as_the_session_writes(tmp_path: Path) -> None:
    lines = [*STARTED, *(said(f"m{n}", 40) for n in range(100))]
    outcome = run_a_step(tmp_path, lines, pause=0.2, allotment_tokens=100)

    assert outcome.state == "tokens_hit"
    log = (tmp_path / "step-0001" / "session.jsonl").read_text()
    assert 3 <= log.count('"assistant"') < 20  # stopped long before all 100 were written


@pytest.mark.parametrize("records", [
    [said("a", 40), said("b", 40)],
    [said("a", 60), said("a", 60), said("a", 60)],  # one response, in several records
], ids=["under", "one-response-several-records"])
def test_a_session_under_its_token_allotment_runs_to_its_end(tmp_path: Path,
                                                             records: list[dict]) -> None:
    outcome = run_a_step(tmp_path, [*STARTED, *records, result()], pause=0.2,
                         allotment_tokens=100)

    assert (outcome.state, outcome.tokens) == ("ok", 100)
    assert not (tmp_path / "ended-by").exists()


def test_a_step_with_no_token_allotment_never_reads_the_record_for_it(tmp_path: Path,
                                                                      monkeypatch) -> None:
    def read(path: Path) -> int:
        raise AssertionError("the record was read for tokens")

    monkeypatch.setattr(claude, "tokens_so_far", read)
    outcome = run_a_step(tmp_path, [*STARTED, said("a", 500), result()], pause=0.2,
                         allotment_tokens=None)

    assert outcome.state == "ok"


@pytest.mark.parametrize("now, state", [(60, "ok"), (120, "tokens_hit")],
                         ids=["under", "over"])
def test_a_resumed_session_is_judged_on_this_runs_tokens_only(tmp_path: Path, now: int,
                                                              state: str) -> None:
    # A real resumed session logs only its own messages; its totals count the earlier ones.
    lines = [*STARTED, said("a", now), turn(now, 10_000 + now)]
    outcome = run_a_step(tmp_path, lines, pause=0.2, hang=state != "ok", allotment_tokens=100,
                         resume_session_id=SESSION, prior_usd=0.01, prior_tokens=10_000)

    assert outcome.state == state


def test_your_stop_is_your_stop_even_at_the_allotment(tmp_path: Path) -> None:
    log = tmp_path / "step-0001" / "session.jsonl"
    outcome = run_a_step(tmp_path, [*STARTED, said("a", 500)], hang=True, allotment_tokens=100,
                         should_stop=lambda: log.exists() and '"a"' in log.read_text())

    assert outcome.state == "stopped"


def test_a_session_stopped_at_its_allotment_without_the_plugin_still_ends_the_run(
        tmp_path: Path) -> None:
    lines = [*hook("SessionStart"), init(None), said("a", 500)]
    outcome = run_a_step(tmp_path, lines, hang=True, allotment_tokens=100)

    assert outcome.state == "plugin_missing"


def test_a_token_cap_ends_the_run_while_its_session_is_still_running(tmp_path: Path) -> None:
    folder = project(tmp_path)
    plugin = tmp_path / "plugin"
    claude_bin = fake_claude(tmp_path, [*hook("SessionStart"), init(plugin), said("a", 500)],
                             hang=True)
    agent = agent_for(tmp_path, claude_bin, plugin_dir=plugin)

    result_ = run_loop(folder, agent, run_id="r1",
                       caps=Caps(money_usd=5.0, tokens=100, step_minutes=5), clock=ticks(),
                       new_session_id=new_ids(), allotment_usd=1.0, allotment_tokens=100)

    assert (result_.exit_code, result_.decision.kind) == (CAP_HIT, "cap_hit")
    assert [r.result for r in result_.ledger.records] == ["tokens_hit"]
    assert result_.ledger.tokens_used == 100  # the step's allotment, as for any cut-off step
