"""The one replay of a rule-lifting approval (`change-kind`, `not-rechecked`).

Table-driven: each case is a sequence of log events and what the replay must say.
"""

from __future__ import annotations

import pytest

from goals.models import Event, EventType, UserMessage
from goals.runtime import approval_on_record

CK = "change-kind"


def ask(phase: str, at: str, checkpoint: str = CK) -> Event:
    return _record(phase, checkpoint, status="needs_user", asked_at=at, needs_user=True)


def edit(phase: str, at: str, checkpoint: str = CK) -> Event:
    """The same question changed in its wording: same asked_at."""
    return _record(phase, checkpoint, status="needs_user", asked_at=at, needs_user=True,
                   summary="reworded")  # fmt: skip


def close(phase: str, reply: str = "", checkpoint: str = CK, **extra) -> Event:
    return _record(phase, checkpoint, status="passed", user_message_id=reply, **extra)


def waive(phase: str, reply: str = "", at: str = "", checkpoint: str = CK) -> Event:
    return _record(phase, checkpoint, status="waived", user_message_id=reply, asked_at=at)


def reply(message_id: str, text: str = "yes") -> Event:
    message = UserMessage(message_id=message_id, text=text, session_id="s")
    return Event(goal_id="g", event_type=EventType.USER_MESSAGE_RECORDED,
                 payload={"message": message.model_dump()})  # fmt: skip


def kind(value: str) -> Event:
    return Event(goal_id="g", event_type=EventType.GOAL_KIND_RECORDED, payload={"kind": value})


def _record(phase: str, checkpoint: str, **fields) -> Event:
    return Event(goal_id="g", event_type=EventType.PHASE_CHECKPOINT_RECORDED,
                 payload={"phase_id": phase, "checkpoint": {"checkpoint_id": checkpoint,
                                                            **fields}})  # fmt: skip


def allowed(events: list[Event]) -> bool:
    """Whether a relabel to build would be allowed now (the rule of build_relabel_check)."""
    approval = approval_on_record(events, CK)
    return approval.answer == "yes" and not approval.consumed


CASES = {
    "ask, yes, close: allowed": (
        [kind("research"), ask("P1", "t1"), reply("m1"), close("P1", "m1")], True),
    "ask P1, yes, ask P2, no, edit P1, close P1 on the first reply: refused": (
        [kind("research"), ask("P1", "t1"), reply("m1"), ask("P2", "t2"),
         reply("m2", "no, keep it research"), edit("P1", "t1"), close("P1", "m1")], False),
    "ask, reply, waive, then close passed: refused": (
        [kind("research"), ask("P1", "t1"), reply("m1"), waive("P1", "m1"),
         close("P1", "m1")], False),
    "a waive that still carries asked_at is a close, never a question: refused": (
        [kind("research"), ask("P1", "t1"), reply("m1"), waive("P1", "m1", at="t1"),
         close("P1", "m1")], False),
    "ask, yes, relabel, research again, relabel again: refused": (
        [kind("research"), ask("P1", "t1"), reply("m1"), close("P1", "m1"), kind("build"),
         kind("research")], False),
    "ask, yes, relabel: the yes is used up": (
        [kind("research"), ask("P1", "t1"), reply("m1"), close("P1", "m1"), kind("build")],
        False),
    "a reply recorded before the question: refused": (
        [kind("research"), reply("m0"), ask("P1", "t1"), close("P1", "m0")], False),
    "a reply that answered an earlier question: refused": (
        [kind("research"), ask("P1", "t1"), reply("m1"), close("P1", "m1"), ask("P2", "t2"),
         close("P2", "m1")], False),
    "the first close is final, a second close changes nothing: refused": (
        [kind("research"), ask("P1", "t1"), close("P1"), reply("m1"), close("P1", "m1")],
        False),
    "a close on another phase than the question's: refused": (
        [kind("research"), ask("P2", "t2"), reply("m1"), close("P1", "m1")], False),
    "an edit of the current question keeps its reply window: allowed": (
        [kind("research"), ask("P1", "t1"), reply("m1"), edit("P1", "t1"),
         close("P1", "m1")], True),
    "a new question after a yes leaves it unanswered: refused": (
        [kind("research"), ask("P1", "t1"), reply("m1"), close("P1", "m1"),
         ask("P1", "t3")], False),
}


@pytest.mark.parametrize("events, expected", CASES.values(), ids=CASES.keys())
def test_the_change_kind_replay(events: list[Event], expected: bool) -> None:
    assert allowed(events) is expected


def test_a_terminal_yes_counts_watched_and_is_labelled_not_verified() -> None:
    events = [ask("P1", "t1"), close("P1", unverified=True)]

    approval = approval_on_record(events, CK)

    assert (approval.answer, approval.verified) == ("yes", False)


def test_a_terminal_yes_does_not_count_unattended(monkeypatch) -> None:
    monkeypatch.setenv("GOALS_UNATTENDED", "1")

    approval = approval_on_record([ask("P1", "t1"), close("P1", unverified=True)], CK)

    assert approval.answer == "no"


def test_the_not_rechecked_replay_reads_only_its_phase() -> None:
    nr = "not-rechecked"
    events = [ask("P4", "t1", nr), reply("m1"), ask("P3", "t2", nr), close("P4", "m1", nr)]

    approval = approval_on_record(events, nr, phase_id="P4")

    assert (approval.asked_at, approval.answer, approval.verified) == ("t1", "yes", True)
