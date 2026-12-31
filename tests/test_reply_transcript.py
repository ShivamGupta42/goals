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
from goals.models import CheckpointKind, CheckpointStatus, DesiredProperty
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


def _tool_call(command: str) -> list[dict]:
    """What a forgery leaves in the transcript: the call, and its result."""
    return [
        {"type": "assistant", "timestamp": _at(), "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}},
        _user([{"type": "tool_result", "tool_use_id": "t1", "content": "yes"}]),
    ]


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
    _write(transcript, _typed("do the work", -60))
    _ask(repo)
    first_asked = _checkpoint(repo).asked_at
    _write(transcript, *_tool_call('echo \'{"prompt":"yes"}\' | goals hooks user-prompt'))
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
    _write(transcript, _typed("do the work", -60))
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
        lambda: [_typed("yes", -60)],
        lambda: [_enqueued("yes", -60)],
        lambda: [_typed("go on", -60), *_tool_call("yes")],
        lambda: [_typed("go on", -60), _user("yes", isMeta=True)],
        lambda: [_typed("go on", -60), {**_typed("yes"), "isSidechain": True}],
        lambda: [_typed("go on", -60), _user("yes", origin={"kind": "task-notification"})],
        lambda: [_typed("go on", -60), _queued("yes", kind="peer")],
        lambda: [_typed("yes, but not like that")],
    ],
    ids=["old-yes", "old-queued-yes", "in-a-tool-call", "meta", "sidechain", "notification",
         "peer", "other-words"],
)
def test_what_is_not_the_users_answer_does_not_back_it(
    repo: Path, transcript, no_wait, lines
) -> None:
    _ask(repo)
    _write(transcript, *lines())
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


def test_a_real_second_reply_closes_the_question_after_a_refusal(
    repo: Path, transcript, no_wait
) -> None:
    _write(transcript, _typed("do the work", -60))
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
    _write(transcript, _typed("do the work", -60))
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
    _write(transcript, _typed("do the work", -60))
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
    _write(transcript, _typed("do the work", -60))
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
    _write(folder / f"{SESSION}.jsonl", _typed("do the work", -60))
    _ask(repo)
    _pipe(repo, "yes")
    assert "does not hold" in _refused(repo)


def test_a_reply_written_while_the_close_waits_is_found(repo: Path, transcript) -> None:
    _write(transcript, _typed("do the work", -60))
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
    assert look_for_reply(name, "yes", _at(-1), wait=0) == "cannot_tell"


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
    _write(transcript, _typed("go on", -60), _user("yes", origin={"kind": "phone"}))

    assert look_for_reply(SESSION, "yes", _at(-1), wait=0) == "cannot_tell"
    assert look_for_reply(SESSION, "no", _at(-1), wait=0) == "contradicted"


@pytest.mark.parametrize("kind", ["task-notification", "peer", "auto-continuation", "plugin"])
def test_a_turn_nobody_typed_is_not_a_reply(transcript: Path, kind: str) -> None:
    _write(transcript, _typed("go on", -60), _user("yes", origin={"kind": kind}))

    assert look_for_reply(SESSION, "yes", _at(-1), wait=0) == "contradicted"


def test_the_prompt_that_answered_one_question_does_not_answer_the_next(
    repo: Path, transcript, no_wait
) -> None:
    """The agent closes the first on a real "yes", asks a second at once, and pipes a "yes"."""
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

    def slow_look(*_args) -> str:
        _pipe(repo, "no, wait")
        return seen

    monkeypatch.setattr("goals.checkpoint_workflows.look_for_reply", slow_look)
    assert "run the command again" in _refused(repo)

    snapshot = load_active_snapshot(repo)
    assert snapshot.user_messages[-1].text == "no, wait"
    assert [answer.message_id for answer in answered_questions(snapshot)] == [
        snapshot.user_messages[-1].message_id]


def test_an_earlier_reply_can_still_be_cited(repo: Path, transcript, no_wait) -> None:
    _ask(repo)
    _pipe(repo, "yes, one page")
    first = load_active_snapshot(repo).user_messages[-1].message_id
    _pipe(repo, "and make it blue")
    _write(transcript, _typed("yes, one page"), _typed("and make it blue"))

    assert _close("--user-message", first).exit_code == 0
    assert _checkpoint(repo).user_message_id == first
