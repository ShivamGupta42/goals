"""The saved record of one unattended run: its caps, what it has used, and each step.

    ledger = start_step(ledger, session_id=..., phase_id=..., started_at=..., allotment_usd=...)
    save_ledger(ledger, path)        # before the session starts, so a crash cannot lose the step
    ...                              # the session runs
    ledger = close_step(ledger, ...) # or decide.after_step, which also updates the stall count

After a crash, `charge_interrupted` closes the step that never got a result.

Standard library only, and no import from the rest of `goals`, like the session
starter beside it. Nothing here reads a clock: every time is passed in.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path


#: How far a money total may fall short of a cap and still count as reaching it.
#: Sums of cents drift in floating point: ten steps of 0.1 add up to just under 1.0.
FLOAT_SLACK = 1e-9
#: The result of a step a crash cut off (`charge_interrupted`).
INTERRUPTED = "interrupted"


def _usable(value: object) -> bool:
    """A real, finite number of at least zero (a bool is not one)."""
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and value >= 0)


def _count(value: object) -> bool:
    """A whole number of at least zero (a bool is not one)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class Caps:
    """The limits one run must stay under. None means no limit of that kind.

    There are no default numbers: the person starting the run picks every one.
    """

    money_usd: float | None = None
    tokens: int | None = None
    active_hours: float | None = None  # summed step time; time waiting for a person is not counted
    step_minutes: float | None = None  # one session's clock, enforced by whoever starts it
    max_steps: int | None = None
    max_failed_reviews: int | None = None  # per phase
    max_stalled_steps: int | None = None  # limit on the stall count; see Ledger.stalled_steps

    def validate(self) -> None:
        """Raise ValueError unless the caps can bound a run.

        A money or token cap must be set, every set cap must be a number above zero,
        and an active-hours cap needs `step_minutes` too, so a step that reports no
        usable time can still be charged its clock.
        """
        if self.money_usd is None and self.tokens is None:
            raise ValueError("set a money cap or a token cap: without one a run has no spend limit")
        for name, value in asdict(self).items():
            if value is not None and not (_usable(value) and value > 0):
                raise ValueError(f"cap {name} must be a number above zero, got {value!r}")
        if self.active_hours is not None and self.step_minutes is None:
            raise ValueError("an active_hours cap needs step_minutes too, so a step that reports "
                             "no usable time can be charged its clock")


@dataclass(frozen=True)
class StepRecord:
    """One agent session the run started. `result` stays None until the step is closed."""

    number: int
    session_id: str | None
    phase_id: str | None
    started_at: str
    allotment_usd: float | None  # the most this step was allowed to spend
    allotment_tokens: int | None
    result: str | None = None  # how the step ended, or "interrupted"
    cost_usd: float | None = None  # what the run was charged for it
    tokens: int | None = None
    seconds: float | None = None
    detail: str | None = None
    left_running: int | None = None  # a process group the step could not stop


@dataclass(frozen=True)
class Ledger:
    """Everything a run must remember between steps and across crashes."""

    caps: Caps
    spent_usd: float = 0.0
    tokens_used: int = 0
    active_seconds: float = 0.0
    steps: int = 0  # started steps, interrupted ones included
    # The stall count: a step that got no phase accepted adds 1, and a silent one (the
    # goal's log did not grow) adds 2; a step that got a phase accepted resets it to 0.
    stalled_steps: int = 0
    failed_reviews: dict[str, int] = field(default_factory=dict)  # phase id -> count
    last_session_id: str | None = None
    asking_session_id: str | None = None  # reserved; not used yet
    stop_reason: str | None = None  # why the run last ended; the loop saves it as it stops
    # Where the run began in the goal's log: the log's length when the run was created.
    # Failed reviews are counted from here, so ones from before the run cannot stop it.
    log_start: int = 0
    records: tuple[StepRecord, ...] = ()

    def __post_init__(self) -> None:
        self.caps.validate()
        for name in ("spent_usd", "tokens_used", "active_seconds"):
            if not _usable(getattr(self, name)):
                raise ValueError(f"{name} must be a finite number of at least zero, "
                                 f"got {getattr(self, name)!r}")
        if not _count(self.log_start):
            raise ValueError(f"log_start must be a whole number of at least zero, "
                             f"got {self.log_start!r}")

    def open_step(self) -> StepRecord | None:
        """The step recorded as started and not yet closed, if there is one."""
        if self.records and self.records[-1].result is None:
            return self.records[-1]
        return None


def start_step(
    ledger: Ledger,
    *,
    session_id: str | None,
    phase_id: str | None,
    started_at: str,
    allotment_usd: float | None,
    allotment_tokens: int | None = None,
) -> Ledger:
    """Record a step as started. Save the result before launching the session.

    Under a money or token cap the step's allotment of it is required and may not
    exceed what is left, so a crashed step can always be charged a known figure.
    """
    if ledger.open_step() is not None:
        raise ValueError(f"step {ledger.steps} is still open: close or charge it first")
    _check_allotment("money", allotment_usd, ledger.caps.money_usd, ledger.spent_usd)
    _check_allotment("token", allotment_tokens, ledger.caps.tokens, ledger.tokens_used)
    record = StepRecord(number=ledger.steps + 1, session_id=session_id, phase_id=phase_id,
                        started_at=started_at, allotment_usd=allotment_usd,
                        allotment_tokens=allotment_tokens)
    return replace(ledger, steps=ledger.steps + 1, last_session_id=session_id,
                   records=(*ledger.records, record))


def _check_allotment(kind: str, allotment: float | None, cap: float | None, used: float) -> None:
    if allotment is not None and not _usable(allotment):
        raise ValueError(f"a step's {kind} allotment must be a finite number of at least zero, "
                         f"got {allotment!r}")
    if cap is None:
        return
    if allotment is None or allotment > cap - used + FLOAT_SLACK:
        raise ValueError(f"a step's {kind} allotment must be set and at most {cap - used!r}, "
                         f"what is left under the cap; got {allotment!r}")


def close_step(
    ledger: Ledger,
    *,
    result: str,
    cost_usd: float | None,
    tokens: int | None,
    seconds: float | None,
    session_id: str | None = None,
    detail: str | None = None,
    left_running: int | None = None,
) -> Ledger:
    """Close the open step and add what it used to the run's totals.

    A figure that was not reported, or is not a usable number (negative, not finite,
    not a number), is charged the step's whole allotment of it: the real figure is
    unknown, and a low guess could spend past a cap. For time that is the step's
    clock when the caps set one.
    """
    step = ledger.open_step()
    if step is None:
        raise ValueError("no step is open: record one with start_step first")
    cost = cost_usd if _usable(cost_usd) else step.allotment_usd
    used = tokens if _usable(tokens) else step.allotment_tokens
    if _usable(seconds):
        seconds = float(seconds)
    else:
        seconds = None if ledger.caps.step_minutes is None else ledger.caps.step_minutes * 60.0
    closed = replace(step, result=result, cost_usd=cost, tokens=used, seconds=seconds,
                     session_id=session_id or step.session_id, detail=detail,
                     left_running=left_running)
    return replace(
        ledger,
        spent_usd=ledger.spent_usd + (cost or 0.0),
        tokens_used=ledger.tokens_used + (used or 0),
        active_seconds=ledger.active_seconds + (seconds or 0.0),
        last_session_id=closed.session_id,
        records=(*ledger.records[:-1], closed),
    )


def charge_interrupted(ledger: Ledger, detail: str | None = None) -> Ledger:
    """Close a step that was started and never got a result, as after a crash.

    What it spent is unknown, so it is charged its whole money and token allotment,
    and its whole clock (`step_minutes`) when the caps set one. `detail` is kept on the
    step, such as what was found of a session it left running. A ledger with no open
    step comes back unchanged.
    """
    if ledger.open_step() is None:
        return ledger
    return close_step(ledger, result=INTERRUPTED, cost_usd=None, tokens=None, seconds=None,
                      detail=detail)


def session_spend(ledger: Ledger, session_id: str) -> tuple[float | None, int | None]:
    """What the ledger charged for the closed steps that ran under `session_id`: money, tokens.

    A session that is resumed reports totals since it began, earlier runs included, so a step that
    resumes it is charged only what they grew by since this. A kind is None, not known,
    when no closed step ran under the session or one of them was charged its allotment of
    that kind instead of a figure it reported: cut off by a crash, or it reported none.
    The ledger does not keep which, so a charge equal to the step's allotment counts as
    unknown too; that can only charge the next step more, never less.
    """
    steps = [record for record in ledger.records
             if record.session_id == session_id and record.result is not None]
    if not steps:
        return None, None
    usd = None if any(_charged_in_full(r, r.cost_usd, r.allotment_usd) for r in steps) \
        else sum(r.cost_usd for r in steps)
    tokens = None if any(_charged_in_full(r, r.tokens, r.allotment_tokens) for r in steps) \
        else sum(r.tokens for r in steps)
    return usd, tokens


def _charged_in_full(record: StepRecord, charged: float | None, allotment: float | None) -> bool:
    return (record.result == INTERRUPTED or charged is None
            or (allotment is not None and charged == allotment))


def to_json(ledger: Ledger) -> str:
    """The ledger as JSON with sorted keys: the same ledger always gives the same bytes.

    A record's `left_running` is written only when it has a value, so a Goals from before
    the key, which refuses a key it does not know, can still read every other ledger."""
    data = asdict(ledger)
    for record in data["records"]:
        if record["left_running"] is None:
            del record["left_running"]
    return json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n"


def from_json(text: str) -> Ledger:
    """Read a ledger written by `to_json`, refusing a damaged one with ValueError.

    Every key must be present and known; the counters and `log_start` must be whole
    numbers of at least zero (the loop checks `log_start` against the goal's log,
    which this module cannot read); the step records must be numbered 1 to n, match
    `steps`, and be closed except the last; and every record needs an allotment for
    each money or token cap. So a damaged file never loads as a fresh or looser ledger.
    The one key that may be absent is a record's `left_running` (see `to_json`); it
    bounds nothing.
    """
    data = json.loads(text)
    _exact_keys("ledger", data, Ledger)
    _exact_keys("caps", data["caps"], Caps)
    if not isinstance(data["records"], list):
        raise ValueError("not a run ledger: records is not a list")
    for record in data["records"]:
        if isinstance(record, dict):
            record.setdefault("left_running", None)
        _exact_keys("step record", record, StepRecord)
    try:
        caps = Caps(**data.pop("caps"))
        records = tuple(StepRecord(**record) for record in data.pop("records"))
        ledger = Ledger(caps=caps, records=records, **data)
    except (TypeError, ValueError) as exc:  # ValueError: the checks in Ledger and Caps
        raise ValueError(f"not a run ledger: {exc}") from exc
    problem = _damage(ledger)
    if problem:
        raise ValueError(f"not a run ledger: {problem}")
    return ledger


def _exact_keys(what: str, data: object, cls: type) -> None:
    if not isinstance(data, dict):
        raise ValueError(f"not a run ledger: the {what} is not a JSON object")
    expected = {f.name for f in fields(cls)}
    if set(data) != expected:
        raise ValueError(f"not a run ledger: the {what} lacks {sorted(expected - set(data))} "
                         f"and has unknown {sorted(set(data) - expected)}")


def _damage(ledger: Ledger) -> str | None:
    """What makes a loaded ledger inconsistent, or None when nothing does."""
    for name in ("steps", "stalled_steps", "log_start"):
        if not _count(getattr(ledger, name)):
            return f"{name} must be a whole number of at least zero, got {getattr(ledger, name)!r}"
    reviews = ledger.failed_reviews
    if not isinstance(reviews, dict) or not all(
        isinstance(phase, str) and _count(count) for phase, count in reviews.items()
    ):
        return f"failed_reviews must map phase ids to whole numbers, got {reviews!r}"
    numbers = [record.number for record in ledger.records]
    if not all(_count(n) for n in numbers) or numbers != list(range(1, len(numbers) + 1)):
        return f"step records must be numbered 1 to {len(numbers)} in order, got {numbers}"
    if ledger.steps != len(numbers):
        return f"steps is {ledger.steps} but there are {len(numbers)} step records"
    if any(record.result is None for record in ledger.records[:-1]):
        return "a step record before the last one is still open"
    for record in ledger.records:
        for kind, cap, allotment in (("money", ledger.caps.money_usd, record.allotment_usd),
                                     ("token", ledger.caps.tokens, record.allotment_tokens)):
            if (cap is not None or allotment is not None) and not _usable(allotment):
                return f"step {record.number} has no usable {kind} allotment, got {allotment!r}"
    return None


def save_ledger(ledger: Ledger, path: Path) -> None:
    """Write the ledger so a crash leaves either the old file or the new one, never part of one.

    The text goes to a temp file in the same folder, then a rename replaces the
    ledger in one step, and the folder is synced so the rename itself survives a
    power cut (skipped where the platform cannot sync a folder). The file is
    private to its owner (mode 0600). A symlink at `path` is replaced by the file,
    never followed. A failed write removes its temp file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(to_json(ledger))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _sync_folder(path.parent)


def _sync_folder(folder: Path) -> None:
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # some platforms and file systems cannot sync a folder
    finally:
        os.close(fd)


def load_ledger(path: Path) -> Ledger:
    """Read the ledger at `path`. Leftover temp files beside it are ignored."""
    return from_json(path.read_text(encoding="utf-8"))
