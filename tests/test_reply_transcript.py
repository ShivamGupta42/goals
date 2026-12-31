"""A recorded reply closes a question only when Claude Code's own transcript does not contradict it.

Issue #94: any shell can pipe a `UserPromptSubmit` JSON into `goals hooks user-prompt`. The lines
written here have the shape Claude Code 2.1.358 was measured to write.
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict
from typer.testing import CliRunner

from goals.checkpoint_workflows import (
    confirmation_lines,
    property_state,
    record_checkpoint,
    waive_checkpoint,
)
from goals.checkpoints import checkpoint_is_asked
from goals.cli import app
from goals.models import (
    CheckpointKind,
    CheckpointStatus,
    DesiredProperty,
    DiscoveryRevision,
    PhaseCheckpoint,
)
from goals.reply_transcript import look_for_reply
from goals.run_state import answered_questions, open_questions
from goals.runtime import create_goal, load_active_snapshot
from goals.storage import GoalsError, _drop_unknown_fields
from test_user_confirmation import _checkpoint, _git_repo

SESSION = "0d2f7c1e-5a43-4c55-9a53-0a3c4a1f9b11"
QUESTION = "Is this what you want: one page, no login?"
MARK = "(Goals could not find it in Claude Code's record)"


def _at(seconds: float = 0) -> str:
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _user(content, seconds: float = 0, **fields) -> dict:
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": content},
            "timestamp": _at(seconds), "sessionId": SESSION, **fields}


def _typed(content, seconds: float = 0) -> dict:
    return _user(content, seconds, origin={"kind": "human"}, promptSource="typed")


def _sdk(content, seconds: float = 0) -> dict:
    return _user(content, seconds, promptSource="sdk")


def _queued(content, seconds: float = 0, kind: str = "human") -> dict:
    return {"type": "attachment", "isSidechain": False, "timestamp": _at(seconds),
            "attachment": {"type": "queued_command", "prompt": content, "commandMode": "prompt",
                           "origin": {"kind": kind}}}


def _enqueued(content, seconds: float = 0) -> dict:
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": _at(seconds),
            "sessionId": SESSION, "content": content}


def _call(command: str, seconds: float = 0, turn: str = "m1") -> dict:
    """A tool call: still running for as long as the file holds no result of it."""
    return {"type": "assistant", "timestamp": _at(seconds), "message": {
        "id": turn, "role": "assistant", "content": [
            {"type": "tool_use", "id": f"call-{turn}", "name": "Bash",
             "input": {"command": command}}]}}


def _result(content: str = "", seconds: float = 0, turn: str = "m1") -> dict:
    return _user([{"type": "tool_result", "tool_use_id": f"call-{turn}", "content": content}],
                 seconds)


def _at_work() -> list[dict]:
    """A saved session in the middle of a command: where every close by an agent runs."""
    return [_typed("do the work", -10), _call("goals ...", -5)]


@pytest.fixture
def transcript(tmp_path: Path, monkeypatch) -> Path:
    config = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    path = config / "projects" / "-some-folder" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    repo = _git_repo(tmp_path / "repo")
    create_goal("ship it", repo, workspace="in_place")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    return repo


@pytest.fixture
def no_wait(monkeypatch) -> None:
    monkeypatch.setattr("goals.checkpoint_workflows.look_for_reply",
                        partial(look_for_reply, wait=0))


def _look(reply: str = "yes", *, recorded: float = -1, used: int = 0) -> str:
    return look_for_reply(SESSION, reply, _at(-1), _at(recorded), used=used, wait=0)


def _write(path: Path, *lines: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)


def _ask(repo: Path, checkpoint_id: str = "alignment") -> None:
    record_checkpoint(repo, "P1", checkpoint_id, kind=CheckpointKind.UNDERSTANDING,
                      status=CheckpointStatus.NEEDS_USER, summary=QUESTION)


def _pipe(repo: Path, text: str) -> None:
    """Hand the reply hook a prompt: what the host does, and what a forger does."""
    payload = {"hook_event_name": "UserPromptSubmit", "prompt": text, "cwd": str(repo),
               "session_id": SESSION}
    done = CliRunner().invoke(app, ["hooks", "user-prompt"], input=json.dumps(payload))
    assert done.exit_code == 0
    assert load_active_snapshot(repo).user_messages


def _close(*extra: str):
    return CliRunner().invoke(
        app, ["checkpoint", "record", "P1", "alignment", "--status", "passed", *extra])


def _refused(repo: Path) -> str:
    done = _close()
    assert done.exit_code == 1, done.stdout
    assert checkpoint_is_asked(_checkpoint(repo))
    return " ".join(done.stdout.split())


# --- contradicted ---------------------------------------------------------- #
def test_a_piped_reply_is_refused_and_the_question_is_open_again(repo: Path, transcript) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    first_asked = _checkpoint(repo).asked_at
    _write(transcript, _call('echo \'{"prompt":"yes"}\' | goals hooks user-prompt', turn="m2"))
    _pipe(repo, "yes")
    assert answered_questions(load_active_snapshot(repo))  # what the forger counted on

    said = _refused(repo)

    assert "Claude Code's record of this session does not hold" in said
    assert "answer again" in said
    assert "goals checkpoint record P1 alignment --status passed --unverified" in said
    checkpoint = _checkpoint(repo)
    assert checkpoint.asked_at > first_asked
    assert checkpoint.asked_summary == QUESTION
    snapshot = load_active_snapshot(repo)
    assert answered_questions(snapshot) == []
    assert [item.checkpoint_id for item in open_questions(snapshot)] == ["alignment"]
    assert "Waiting on: you" in CliRunner().invoke(app, ["check"]).stdout


def test_waiving_or_citing_the_piped_reply_is_refused_too(
    repo: Path, transcript, no_wait
) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    _pipe(repo, "yes")
    with pytest.raises(GoalsError, match="does not hold"):
        waive_checkpoint(repo, "P1", "alignment", "not needed")
    _pipe(repo, "yes")
    cited = load_active_snapshot(repo).user_messages[-1].message_id
    assert "does not hold" in " ".join(_close("--user-message", cited).stdout.split())
    assert checkpoint_is_asked(_checkpoint(repo))


@pytest.mark.parametrize(
    "lines",
    [
        lambda: [_typed("yes", -10)],
        lambda: [_enqueued("yes", -10), _typed("go on", -10)],
        lambda: [_typed("go on", -10), _call("yes"), _result("yes")],
        lambda: [_typed("go on", -10), _user("yes", isMeta=True)],
        lambda: [_typed("go on", -10), {**_typed("yes"), "isSidechain": True}],
        lambda: [_typed("go on", -10), _user("yes", origin={"kind": "task-notification"})],
        lambda: [_typed("go on", -10), _queued("yes", kind="peer")],
        lambda: [_typed("yes, but not like that")],
    ],
    ids=["old-yes", "old-queued-yes", "in-a-tool-call", "meta", "sidechain", "notification",
         "peer", "other-words"],
)
def test_what_is_not_the_users_answer_does_not_back_it(
    repo: Path, transcript, no_wait, lines
) -> None:
    _ask(repo)
    _write(transcript, *lines(), _call("goals ...", turn="m2"))
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


def test_a_real_second_reply_closes_the_question_after_a_refusal(
    repo: Path, transcript, no_wait
) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    _pipe(repo, "yes")
    _refused(repo)
    _write(transcript, _typed("yes, one page"))
    _pipe(repo, "yes, one page")
    done = _close()
    assert done.exit_code == 0, done.stdout
    assert "Closed on the user's reply: \"yes, one page\"" in done.stdout
    assert MARK not in " ".join(done.stdout.split())


def test_a_refused_reply_can_be_closed_from_a_terminal_as_not_verified(
    repo: Path, transcript, no_wait, monkeypatch
) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    _pipe(repo, "yes")
    _refused(repo)
    assert _close("--unverified").exit_code == 1  # not from the agent's own shell
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    done = _close("--unverified")
    assert done.exit_code == 0, done.stdout
    assert "Not verified" in done.stdout


def test_a_rule_lifting_approval_is_not_told_to_use_unverified(
    repo: Path, transcript, no_wait
) -> None:
    _write(transcript, *_at_work())
    record_checkpoint(repo, "P1", "change-kind", kind=CheckpointKind.APPROVAL,
                      status=CheckpointStatus.NEEDS_USER, summary="Make it a build goal?")
    _pipe(repo, "yes")
    with pytest.raises(GoalsError, match="does not hold") as refused:
        record_checkpoint(repo, "P1", "change-kind", status=CheckpointStatus.PASSED)
    assert "--status passed --unverified" not in str(refused.value)
    assert "--unverified is not accepted" in str(refused.value)


# --- found ----------------------------------------------------------------- #
LONG = "yes: " + "one page, no login. " * 150
ODD = "  oui, déjà vu 🎉 a\u00a0b e\u0301 \n"


@pytest.mark.parametrize(
    ("reply", "line"),
    [
        ("yes", _typed),
        ("yes", _sdk),
        ("yes", _queued),
        ("yes", _enqueued),
        (LONG, _typed),
        (ODD, _typed),
        ("yes [Image #1]", lambda text: _typed([{"type": "text", "text": text},
                                                {"type": "image", "source": {}}])),
    ],
    ids=["typed", "sdk", "queued-command", "enqueue-only", "long", "unicode-and-blanks", "image"],
)
def test_a_reply_the_transcript_holds_closes_the_question(
    repo: Path, transcript, reply, line
) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    _write(transcript, line(reply))
    _pipe(repo, reply)
    done = _close()
    assert done.exit_code == 0, done.stdout
    checkpoint = _checkpoint(repo)
    assert checkpoint.status == CheckpointStatus.PASSED
    assert checkpoint.reply_not_found is False
    assert MARK not in " ".join(done.stdout.split())


def test_the_default_config_folder_is_read_too(repo: Path, no_wait, monkeypatch) -> None:
    folder = Path(os.environ["HOME"]) / ".claude" / "projects" / "-x"
    folder.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(repo / "nowhere"))
    _write(folder / f"{SESSION}.jsonl", *_at_work())
    _ask(repo)
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


def test_a_reply_written_while_the_close_waits_is_found(repo: Path, transcript) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    _pipe(repo, "yes")
    late = threading.Timer(0.5, _write, [transcript, _typed("yes")])
    late.start()
    started = time.monotonic()
    done = _close()
    late.join()
    assert done.exit_code == 0, done.stdout
    assert 0.4 < time.monotonic() - started < 1.9
    assert _checkpoint(repo).reply_not_found is False


# --- cannot tell ----------------------------------------------------------- #
def _no_transcript(path: Path) -> None:
    pass


def _unreadable(path: Path) -> None:
    path.mkdir()  # opening it fails for every user, root too


def _only_unknown_lines(path: Path) -> None:
    path.write_bytes(b'not json\n\xff\xfe\n[1]\n{"type":"prompt.v9","text":"yes"}\n'
                     b'{"type":"user","message":{"content":"yes"}}\n{"type":"user"')


@pytest.mark.parametrize("prepare", [_no_transcript, _unreadable, _only_unknown_lines])
def test_a_reply_goals_cannot_check_closes_with_a_mark(
    repo: Path, transcript, no_wait, prepare
) -> None:
    prepare(transcript)
    _ask(repo)
    _pipe(repo, "yes")
    done = _close()
    assert done.exit_code == 0, done.stdout
    assert f"Closed on the user's reply: \"yes\" {MARK}" in " ".join(done.stdout.split())
    assert _checkpoint(repo).reply_not_found is True
    assert any(MARK in line for line in confirmation_lines(load_active_snapshot(repo)))


def test_a_closed_question_keeps_its_mark_and_asking_again_drops_it(repo: Path, transcript) -> None:
    _ask(repo)
    _pipe(repo, "yes")
    assert _close().exit_code == 0
    assert _close("--notes", "later").exit_code == 0
    assert _checkpoint(repo).reply_not_found is True
    _ask(repo)
    assert _checkpoint(repo).reply_not_found is False


def test_a_desired_property_shows_the_mark(repo: Path, transcript) -> None:
    _ask(repo)
    _pipe(repo, "yes, quick")
    assert _close().exit_code == 0
    wanted = DesiredProperty(property_id="alignment", statement="quick", proof="user",
                             phase_id="P1")
    assert property_state(load_active_snapshot(repo), wanted) == (
        f'you said yes: "yes, quick" {MARK}')


@pytest.mark.parametrize("codex", [False, True])
def test_a_goal_no_claude_code_session_touched_sees_no_change(
    repo: Path, monkeypatch, codex: bool
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    if codex:
        monkeypatch.setenv("CODEX_SANDBOX", "seatbelt")
    _ask(repo)
    _pipe(repo, "yes")  # a Codex hook names its session too
    done = _close()
    assert done.exit_code == 0, done.stdout
    assert _checkpoint(repo).reply_not_found is False
    assert "could not find it" not in " ".join(done.stdout.split())


@pytest.mark.parametrize("name", ["../../x", "*", "", "a/b"])
def test_a_session_id_is_never_used_as_a_path_or_pattern(transcript, name: str) -> None:
    _write(transcript, _typed("do the work"))
    assert look_for_reply(name, "yes", _at(-1), _at(), wait=0) == "cannot_tell"


# --- older Goals ----------------------------------------------------------- #
def test_an_older_goals_drops_the_mark_on_load(repo: Path, transcript) -> None:
    """The loader every version since 0.2 has strips a field its model lacks."""
    _ask(repo)
    _pipe(repo, "yes")
    assert _close().exit_code == 0

    class Older(BaseModel):
        model_config = ConfigDict(extra="forbid")
        checkpoint_id: str
        user_message_id: str

    written = _checkpoint(repo).model_dump()
    assert written["reply_not_found"] is True
    assert set(_drop_unknown_fields(written, Older)) == {"checkpoint_id", "user_message_id"}


def test_a_reply_under_an_origin_goals_does_not_know_is_not_refused(transcript: Path) -> None:
    """A later Claude Code may mark a person's prompt in a new way."""
    _write(transcript, _typed("go on", -10), _user("yes", origin={"kind": "phone"}))

    assert _look("yes") == "cannot_tell"
    assert _look("no") == "contradicted"


@pytest.mark.parametrize("kind", ["task-notification", "peer", "auto-continuation", "plugin"])
def test_a_turn_nobody_typed_is_not_a_reply(transcript: Path, kind: str) -> None:
    _write(transcript, _typed("go on", -10), _user("yes", origin={"kind": kind}))

    assert _look("yes") == "contradicted"


def test_the_prompt_that_answered_one_question_does_not_answer_the_next(
    repo: Path, transcript, no_wait
) -> None:
    """The agent closes the first on a real "yes", asks a second at once, and pipes a "yes"."""
    _write(transcript, *_at_work())
    _ask(repo)
    _pipe(repo, "yes")
    _write(transcript, _typed("yes", 0))
    assert _close().exit_code == 0

    _ask(repo, "second")
    _pipe(repo, "yes")
    with pytest.raises(GoalsError, match="does not hold"):
        record_checkpoint(repo, "P1", "second", status=CheckpointStatus.PASSED)


@pytest.mark.parametrize("seen", ["found", "contradicted"])
def test_a_reply_that_comes_during_the_look_is_not_lost(repo: Path, monkeypatch, seen) -> None:
    _ask(repo)
    _pipe(repo, "yes")

    def slow_look(*_args, **_kwargs) -> str:
        _pipe(repo, "no, wait")
        return seen

    monkeypatch.setattr("goals.checkpoint_workflows.look_for_reply", slow_look)
    assert "run the command again" in _refused(repo)

    answered = answered_questions(load_active_snapshot(repo))
    assert [answer.reply_text for answer in answered] == ["no, wait"]


def test_an_earlier_reply_can_still_be_cited(repo: Path, transcript, no_wait) -> None:
    _ask(repo)
    _pipe(repo, "yes, one page")
    first = load_active_snapshot(repo).user_messages[-1].message_id
    _pipe(repo, "and make it blue")
    _write(transcript, _typed("yes, one page"), _typed("and make it blue"))

    assert _close("--user-message", first).exit_code == 0
    assert _checkpoint(repo).user_message_id == first


# --- one prompt, one question ---------------------------------------------- #
def _closed(repo: Path, checkpoint_id: str) -> PhaseCheckpoint:
    return record_checkpoint(repo, "P1", checkpoint_id, status=CheckpointStatus.PASSED)


ONE_YES = {
    "typed": lambda: [_typed("yes")],
    "headless": lambda: [_enqueued("yes"), _sdk("yes")],
    "queued": lambda: [_enqueued("yes"), _user("yes", promptSource="queued")],
    "mid-turn": lambda: [_enqueued("yes"), _queued("yes")],
    "waiting": lambda: [_enqueued("yes")],
}


@pytest.mark.parametrize("lines", ONE_YES.values(), ids=ONE_YES)
@pytest.mark.parametrize("second", ["change-kind", "second"])
def test_one_prompt_closes_one_question(repo: Path, transcript, no_wait, second, lines) -> None:
    _ask(repo)
    _ask(repo, second)
    _write(transcript, *lines(), _call("goals ..."))
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is False
    _pipe(repo, "yes")
    with pytest.raises(GoalsError, match="does not hold"):
        _closed(repo, second)


@pytest.mark.parametrize("lines", ONE_YES.values(), ids=ONE_YES)
def test_two_prompts_close_two_questions(repo: Path, transcript, no_wait, lines) -> None:
    _ask(repo)
    _ask(repo, "second")
    _write(transcript, *lines(), *lines())
    _pipe(repo, "yes")
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is False
    assert _closed(repo, "second").reply_not_found is False


def test_other_words_do_not_use_up_a_reply(repo: Path, transcript, no_wait) -> None:
    _ask(repo)
    _ask(repo, "second")
    _write(transcript, _typed("yes, one page"), _typed("yes"))
    _pipe(repo, "yes, one page")
    assert _closed(repo, "alignment").reply_not_found is False
    _pipe(repo, "yes")
    assert _closed(repo, "second").reply_not_found is False


def test_a_yes_to_an_earlier_question_does_not_use_up_the_next(
    repo: Path, transcript, no_wait
) -> None:
    _ask(repo)
    _write(transcript, _typed("yes"))
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is False
    _ask(repo, "second")
    _write(transcript, _typed("yes", 1))
    _pipe(repo, "yes")
    assert _closed(repo, "second").reply_not_found is False


def test_a_forged_reply_beside_a_real_one_does_not_hurt_it(
    repo: Path, transcript, no_wait
) -> None:
    _ask(repo)
    _write(transcript, _typed("yes"))
    _pipe(repo, "yes")
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is False


def test_a_queued_prompt_is_dated_when_it_was_typed(repo: Path, transcript, no_wait) -> None:
    """Its line is written when it is delivered: here, after the next question was asked."""
    typed_at = int(time.time() * 1000) - 2000
    _ask(repo)
    _write(transcript, _enqueued("yes", -2), _typed("go on", -10),
           _user("yes", 1, promptSource="queued", sentAtMs=typed_at))
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


def test_two_closes_at_once_do_not_share_a_prompt(repo: Path, transcript, monkeypatch) -> None:
    _ask(repo)
    _ask(repo, "second")
    _write(transcript, _typed("yes"))
    _pipe(repo, "yes")
    _pipe(repo, "yes")
    first = load_active_snapshot(repo).user_messages[0].message_id

    def slow_look(*args, **kwargs) -> str:
        monkeypatch.setattr("goals.checkpoint_workflows.look_for_reply", look_for_reply)
        record_checkpoint(repo, "P1", "second", status=CheckpointStatus.PASSED,
                          user_message_id=first)
        return "found"

    monkeypatch.setattr("goals.checkpoint_workflows.look_for_reply", slow_look)
    assert "run the command again" in _refused(repo)


def test_a_file_reached_by_two_paths_counts_once(transcript: Path, monkeypatch) -> None:
    home = Path(os.environ["HOME"])
    (home / ".claude").symlink_to(transcript.parents[2])
    _write(transcript, _typed("yes"))
    assert _look("yes", used=0) == "found"
    assert _look("yes", used=1) == "contradicted"


# --- a transcript that cannot speak for the reply --------------------------- #
SAVED_THEN_NOT = {
    "at-once": lambda: [_typed("do the work", -3), _call("true", -3), _result("", -2)],
    "asked-in-the-saved-session": lambda: [_typed("do the work", -1), _call("goals ask", -1),
                                           _result("asked", 0)],
    "old-crash": lambda: [_call("sleep 99", -90, "m0"), _typed("do the work", -60),
                          _call("true", -59, "m1"), _result("", -58, "m1")],
}


@pytest.mark.parametrize("lines", SAVED_THEN_NOT.values(), ids=SAVED_THEN_NOT)
def test_a_session_that_is_not_saved_contradicts_nothing(
    repo: Path, transcript, no_wait, lines
) -> None:
    """Resumed with --no-session-persistence: the hook runs, and the file stays as it was."""
    _ask(repo)
    _write(transcript, *lines())
    time.sleep(0.01)
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is True


@pytest.mark.parametrize("before", [2, 90])
def test_a_forgery_in_one_command_is_refused(repo: Path, transcript, no_wait, before) -> None:
    """Ask, pipe and close in one call: its own line is the last one, and is older than the ask."""
    _write(transcript, _typed("do the work", -99), _call("sleep; ask; pipe; close", -before))
    _ask(repo)
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


def test_one_of_several_calls_still_running_is_enough(transcript: Path) -> None:
    running, done = _call("a", -3), _call("b", -3)
    done["message"]["content"][0]["id"] = "call-b"
    result = _result("", -2)
    result["message"]["content"][0]["tool_use_id"] = "call-b"
    _write(transcript, _typed("do the work", -4), running, done, result)
    assert _look() == "contradicted"


def test_a_line_after_the_reply_shows_the_session_is_saved(transcript: Path) -> None:
    """A piped reply, closed later, when the call that piped it is done."""
    _write(transcript, _typed("do the work", -9), _call("pipe", -8), _result("", -7))
    assert _look(recorded=-6) == "cannot_tell"
    _write(transcript, {"type": "system", "timestamp": _at(-5)})
    assert _look(recorded=-6) == "contradicted"


def test_a_call_being_written_gets_the_same_two_seconds(repo: Path, transcript) -> None:
    _write(transcript, _typed("do the work", -3), _call("true", -3), _result("", -2))
    _ask(repo)
    _pipe(repo, "yes")
    call = _call("close", -1, "m2")  # dated before the reply, and on disk after the close starts
    late = threading.Timer(0.5, _write, [transcript, call])
    late.start()
    assert "does not hold" in _refused(repo)
    late.join()


def test_a_reply_closed_with_the_mark_uses_up_no_prompt(repo: Path, transcript, no_wait) -> None:
    """The first yes came while the session was not saved, the second when it was again."""
    _ask(repo)
    _ask(repo, "second")
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is True
    _write(transcript, *_at_work(), _typed("yes"))
    _pipe(repo, "yes")
    assert _closed(repo, "second").reply_not_found is False


def test_a_new_line_format_contradicts_nothing(transcript: Path) -> None:
    old = {**_typed("do the work"), "version": "2.1.358"}
    new = {"type": "prompt.v9", "text": "yes", "timestamp": _at(), "version": "3.0.0"}
    _write(transcript, old)
    assert _look("yes") == "contradicted"
    _write(transcript, new)
    assert _look("yes") == "cannot_tell"
    _write(transcript, {**_typed("go on"), "version": "3.0.0"})
    assert _look("yes") == "contradicted"


@pytest.mark.parametrize("name", ["change-kind", "not-rechecked"])
def test_an_approval_that_lifts_a_rule_needs_a_reply_goals_can_find(
    repo: Path, transcript, monkeypatch, name
) -> None:
    _ask(repo, name)
    _pipe(repo, "yes")
    asked = _checkpoint(repo, name)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(repo / "elsewhere"))
    with pytest.raises(GoalsError, match="typed in Claude Code, not in Codex or another program"):
        _closed(repo, name)
    assert _checkpoint(repo, name) == asked  # open, and not asked again


def test_that_approval_closes_as_before_without_a_claude_code_session(
    repo: Path, monkeypatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    _ask(repo, "change-kind")
    _pipe(repo, "yes")
    assert _closed(repo, "change-kind").reply_not_found is False


# --- scheduled prompts ------------------------------------------------------ #
def _scheduled(content: str) -> list[dict]:
    return [_enqueued(content), _user(content, isMeta=True, promptSource="system",
                                      turnOrigin="scheduled")]


def test_a_scheduled_prompt_is_not_a_reply(repo: Path, transcript, no_wait) -> None:
    _write(transcript, *_at_work())
    _ask(repo)
    _write(transcript, *_scheduled("yes"))
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


@pytest.mark.parametrize("lines", ONE_YES.values(), ids=ONE_YES)
def test_a_real_reply_beside_a_scheduled_one_counts(
    repo: Path, transcript, no_wait, lines
) -> None:
    _ask(repo)
    _write(transcript, *_scheduled("yes"), *lines())
    _pipe(repo, "yes")
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is False


# --- behaviour no test held ------------------------------------------------- #
def test_a_waiver_carries_the_mark(repo: Path, transcript, no_wait) -> None:
    _ask(repo)
    _pipe(repo, "skip it")
    assert waive_checkpoint(repo, "P1", "alignment", "not needed").reply_not_found is True


def test_a_session_on_any_event_is_enough_for_the_mark(repo: Path, monkeypatch) -> None:
    record_checkpoint(repo, "P1", "note", status=CheckpointStatus.PASSED)  # from the session
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    _ask(repo)
    assert _checkpoint(repo).asked_session == ""
    _pipe(repo, "yes")
    assert _closed(repo, "alignment").reply_not_found is True


def test_a_revision_drops_the_mark(repo: Path, transcript) -> None:
    from goals.storage import _reset_understanding

    checkpoint = PhaseCheckpoint(checkpoint_id="alignment", title="t", reply_not_found=True)
    _reset_understanding(checkpoint, DiscoveryRevision(reason="changed"))
    assert checkpoint.reply_not_found is False


def test_one_text_block_of_several_can_be_the_reply(transcript: Path) -> None:
    blocks = [{"type": "text", "text": "<ide_opened_file>a.py</ide_opened_file>"},
              {"type": "text", "text": "yes"}]
    _write(transcript, _typed(blocks))
    assert _look("yes") == "found"
