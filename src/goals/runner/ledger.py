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
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path


def _usable(value: object) -> bool:
    """A real, finite number of at least zero (a bool is not one)."""
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and value >= 0)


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
    max_stalled_steps: int | None = None  # steps in a row that got no phase accepted

    def validate(self) -> None:
        """Raise ValueError unless a money or token cap is set and every set cap is above zero."""
        if self.money_usd is None and self.tokens is None:
            raise ValueError("set a money cap or a token cap: without one a run has no spend limit")
        for name, value in asdict(self).items():
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
                math.isfinite(value) and value > 0
            ):
                raise ValueError(f"cap {name} must be a number above zero, got {value!r}")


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


@dataclass(frozen=True)
class Ledger:
    """Everything a run must remember between steps and across crashes."""

    caps: Caps
    spent_usd: float = 0.0
    tokens_used: int = 0
    active_seconds: float = 0.0
    steps: int = 0  # started steps, interrupted ones included
    stalled_steps: int = 0
    failed_reviews: dict[str, int] = field(default_factory=dict)  # phase id -> count
    last_session_id: str | None = None
    asking_session_id: str | None = None  # the session that asked the open question
    stop_reason: str | None = None
    records: tuple[StepRecord, ...] = ()

    def __post_init__(self) -> None:
        self.caps.validate()
        for name in ("spent_usd", "tokens_used", "active_seconds"):
            if not _usable(getattr(self, name)):
                raise ValueError(f"{name} must be a finite number of at least zero, "
                                 f"got {getattr(self, name)!r}")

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
    if cap is None:
        return
    if allotment is None or allotment > cap - used:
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
                     session_id=session_id or step.session_id, detail=detail)
    return replace(
        ledger,
        spent_usd=ledger.spent_usd + (cost or 0.0),
        tokens_used=ledger.tokens_used + (used or 0),
        active_seconds=ledger.active_seconds + (seconds or 0.0),
        last_session_id=closed.session_id,
        records=(*ledger.records[:-1], closed),
    )


def charge_interrupted(ledger: Ledger) -> Ledger:
    """Close a step that was started and never got a result, as after a crash.

    What it spent is unknown, so it is charged its whole money and token allotment,
    and its whole clock (`step_minutes`) when the caps set one. A ledger with no open
    step comes back unchanged.
    """
    if ledger.open_step() is None:
        return ledger
    return close_step(ledger, result="interrupted", cost_usd=None, tokens=None, seconds=None)


def to_json(ledger: Ledger) -> str:
    """The ledger as JSON with sorted keys: the same ledger always gives the same bytes."""
    return json.dumps(asdict(ledger), sort_keys=True, indent=2, allow_nan=False) + "\n"


def from_json(text: str) -> Ledger:
    """Read a ledger written by `to_json`. Unknown or missing keys raise ValueError."""
    data = json.loads(text)
    try:
        caps = Caps(**data.pop("caps"))
        records = tuple(StepRecord(**record) for record in data.pop("records"))
        return Ledger(caps=caps, records=records, **data)
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"not a run ledger: {exc}") from exc


def save_ledger(ledger: Ledger, path: Path) -> None:
    """Write the ledger so a crash leaves either the old file or the new one, never part of one.

    The text goes to a temp file in the same folder, then a rename replaces the
    ledger in one step. A failed write removes its temp file.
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


def load_ledger(path: Path) -> Ledger:
    """Read the ledger at `path`. Leftover temp files beside it are ignored."""
    return from_json(path.read_text(encoding="utf-8"))
