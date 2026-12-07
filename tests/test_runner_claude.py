"""Tests for goals.runner.claude: one headless Claude Code session. No model is ever called.

`claude` is a small script in a temp folder that prints stream-json lines.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from goals.runner.claude import (
    SessionRequest,
    build_command,
    run_session,
    session_ending,
)

INIT = {"type": "system", "subtype": "init", "session_id": "S-1", "model": "claude-haiku-5-5",
        "claude_code_version": "2.1.331"}

FAKE = '''#!{python}
import json, os, signal, subprocess, sys, time
from pathlib import Path

lines = {lines!r}
for line in lines:
    print(json.dumps(line), flush=True)
mode = {mode!r}
if mode == "hang":
    # A child that ignores SIGTERM, so only the group SIGKILL can stop it.
    child = subprocess.Popen([sys.executable, "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"])
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(0.5)
    Path({pid_file!r}).write_text(str(child.pid))
    time.sleep(300)
print("to stderr", file=sys.stderr)
sys.exit({exit_code})
'''


def fake_claude(tmp_path: Path, lines: list[dict], *, mode: str = "", exit_code: int = 0) -> Path:
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(exist_ok=True)
    script.write_text(FAKE.format(python=sys.executable, lines=lines, mode=mode,
                                  pid_file=str(tmp_path / "child.pid"), exit_code=exit_code))
    script.chmod(0o755)
    return script


def request(tmp_path: Path, claude_bin: Path, **changes) -> SessionRequest:
    fields = dict(
        prompt="do the thing", cwd=tmp_path, model="haiku", plugin_dir=tmp_path / "plugin",
        add_dir=tmp_path, allowed_tools=["Read"], budget_usd=1.0, timeout_seconds=30,
        log_path=tmp_path / "session.jsonl", env=dict(os.environ), claude_bin=str(claude_bin),
    )
    fields.update(changes)
    return SessionRequest(**fields)


def result_record(**fields) -> dict:
    return {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.02,
            "modelUsage": {"claude-haiku-5-5": {}}, **fields}


# ---------------------------------------------------------------- the argument list


def test_build_command_matches_the_bench_list() -> None:
    req = SessionRequest(
        prompt="p", cwd=Path("/w"), model="haiku", plugin_dir=Path("/plugin"),
        add_dir=Path("/run"), allowed_tools=["Read", "Task"], budget_usd=0.5,
        timeout_seconds=60, log_path=Path("/run/s.jsonl"), resume_id="S-1", note="stop",
        claude_bin="/bin/claude",
    )
    assert build_command(req) == [
        "/bin/claude", "-p", "p", "--model", "haiku", "--setting-sources", "project,local",
        "--plugin-dir", "/plugin", "--add-dir", "/run", "--permission-mode", "acceptEdits",
        "--permission-prompts", "none", "--max-budget-usd", "0.50", "--resume", "S-1",
        "--append-system-prompt", "stop", "--allowedTools", "Read", "Task",
        "--output-format", "stream-json", "--verbose", "--include-hook-events",
    ]


#: A request built the way the bench builds one (`bench/run.py` `session_request`), and the
#: argument list it gave before the adapter's fields were added, copied out by hand. A
#: change to the session starter must not change one byte of what the bench runs.
_BENCH_STYLE = dict(
    prompt="/goals:create Add a thing", cwd=Path("/tmp/run/app"), model="haiku",
    plugin_dir=Path("/plugin"), add_dir=Path("/tmp/run"), allowed_tools=["Read", "Bash(git:*)"],
    budget_usd=0.555, timeout_seconds=600, log_path=Path("/tmp/run/step1/session.jsonl"),
    env={"PATH": "/bin", "CLAUDE_CODE_SUBAGENT_MODEL": "haiku"},
    claude_bin="/usr/local/bin/claude",
)
_BENCH_COMMAND = [
    "/usr/local/bin/claude", "-p", "/goals:create Add a thing", "--model", "haiku",
    "--setting-sources", "project,local", "--plugin-dir", "/plugin", "--add-dir", "/tmp/run",
    "--permission-mode", "acceptEdits", "--permission-prompts", "none",
    "--max-budget-usd", "0.56", "--allowedTools", "Read", "Bash(git:*)",
    "--output-format", "stream-json", "--verbose", "--include-hook-events",
]


@pytest.mark.parametrize("changes, expected", [
    ({"resume_id": None, "note": None}, _BENCH_COMMAND),
    ({"resume_id": "S-1", "note": "stop after phase 2"}, [
        "/usr/local/bin/claude", "-p", "/goals:create Add a thing", "--model", "haiku",
        "--setting-sources", "project,local", "--plugin-dir", "/plugin", "--add-dir", "/tmp/run",
        "--permission-mode", "acceptEdits", "--permission-prompts", "none",
        "--max-budget-usd", "0.56", "--resume", "S-1",
        "--append-system-prompt", "stop after phase 2", "--allowedTools", "Read", "Bash(git:*)",
        "--output-format", "stream-json", "--verbose", "--include-hook-events",
    ]),
], ids=["fresh", "resumed-with-note"])
def test_a_bench_style_request_gives_the_same_command_byte_for_byte(changes, expected) -> None:
    command = build_command(SessionRequest(**_BENCH_STYLE, **changes))
    assert command == expected
    assert "\0".join(command).encode() == "\0".join(expected).encode()


def test_build_command_leaves_out_resume_and_note_when_unset() -> None:
    req = SessionRequest(
        prompt="p", cwd=Path("/w"), model="haiku", plugin_dir=Path("/plugin"),
        add_dir=Path("/run"), allowed_tools=[], budget_usd=1, timeout_seconds=60,
        log_path=Path("/run/s.jsonl"),
    )
    cmd = build_command(req)
    assert cmd[0] == "claude"
    assert "--resume" not in cmd and "--append-system-prompt" not in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "--output-format"


# ---------------------------------------------------------------- how a session ended


def test_finished(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [INIT, result_record()])
    result = run_session(request(tmp_path, claude))
    assert result.state == "finished"
    assert result.session_id == "S-1"
    assert result.cost_usd == 0.02
    assert result.models_used == ["claude-haiku-5-5"]
    assert result.exit_code == 0
    assert result.detail == "success"
    saved = [json.loads(line) for line in (tmp_path / "session.jsonl").read_text().splitlines()]
    assert saved[0] == INIT
    assert (tmp_path / "session.stderr").read_text() == "to stderr\n"


def test_budget_hit(tmp_path: Path) -> None:
    end = result_record(subtype="error_max_budget_usd", is_error=True, total_cost_usd=1.01)
    claude = fake_claude(tmp_path, [INIT, end], exit_code=1)
    result = run_session(request(tmp_path, claude))
    assert result.state == "budget_hit"
    assert result.cost_usd == 1.01
    assert result.exit_code == 1


def test_error_result(tmp_path: Path) -> None:
    end = result_record(subtype="error_during_execution", is_error=True, api_error_status=529)
    claude = fake_claude(tmp_path, [INIT, end], exit_code=1)
    result = run_session(request(tmp_path, claude))
    assert result.state == "error"
    assert result.detail == "error_during_execution (API status 529)"
    assert result.session_id == "S-1"


def test_no_result_record_is_an_error(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [INIT], exit_code=3)
    result = run_session(request(tmp_path, claude))
    assert result.state == "error"
    assert result.detail == "ended without a result record (exit code 3)"
    assert result.models_used == ["claude-haiku-5-5"]  # from the init record


def test_no_init_record_means_it_did_not_start(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [{"type": "note", "text": "not a session"}], exit_code=1)
    result = run_session(request(tmp_path, claude))
    assert result.state == "didnt_start"
    assert result.session_id is None
    assert result.exit_code == 1


def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [INIT], mode="hang")
    started = time.monotonic()
    result = run_session(request(tmp_path, claude, timeout_seconds=2))
    assert result.state == "timed_out"
    assert result.session_id == "S-1"  # what the session said before it was stopped
    assert result.exit_code is not None and result.exit_code < 0  # killed by a signal
    assert time.monotonic() - started < 30
    child = int((tmp_path / "child.pid").read_text())
    for _ in range(50):  # the child must be gone too, not only `claude` itself
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("a child of the timed-out session is still running")


def test_runs_in_cwd_with_the_given_env(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(
        f"#!{sys.executable}\nimport json, os\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': os.getcwd(),"
        " 'model': os.environ.get('MARK')}))\n"
    )
    claude.chmod(0o755)
    result = run_session(request(tmp_path, claude, cwd=work, env={"MARK": "m"}))
    assert result.session_id == str(work.resolve())
    assert result.models_used == ["m"]


# ---------------------------------------------------------------- reading the record


def test_session_ending_keeps_an_error_and_takes_the_last_result() -> None:
    records = [
        INIT,
        result_record(subtype="error_during_execution", is_error=True, api_error_status=500),
        result_record(total_cost_usd=0.5, modelUsage={"b": {}, "a": {}}),
    ]
    end = session_ending(records)
    assert end["started"] is True
    assert end["ended"] == "success"
    assert end["error"] == "error_during_execution (API status 500)"
    assert end["cost_usd"] == 0.5
    assert end["models_used"] == ["a", "b"]
    assert end["budget_hit"] is False
    assert end["claude_code_version"] == "2.1.331"


def test_session_ending_of_an_empty_record() -> None:
    assert session_ending([]) == {
        "started": False, "session_id": None, "model": None, "claude_code_version": None,
        "ended": None, "error": None, "budget_hit": False, "cost_usd": None, "models_used": [],
    }
