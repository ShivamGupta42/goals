"""The files a check reads, and whether they still are what it read.

A passing check proves something about one version of its inputs. ``goals phase
verify`` takes each input's sha256 just before it runs the check; anything that
reads the proof later hashes the file again, and a changed or missing input makes
the proof stale.

Paths are relative to the goal's folder and may not leave it: they are written to
the portable spec, which must not carry machine paths.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from goals.models import Verification


#: The files in a goal's folder that the agent writes and Goals never rewrites.
AGENT_DOCUMENTS = ("plan.md", "review.md")


def goals_record_refusal(worktree: Path, raw: str) -> str:
    """Why ``raw`` can't be a check's input because it is one of Goals' own records, or "".

    Goals rewrites its records as it works (every recorded result rewrites goal.json and
    the log), so a proof that rests on one is stale at once. Names are compared without
    case: some file systems open `goal.md` for `GOAL.md`.
    """
    try:
        inside = (worktree / raw).resolve().relative_to(worktree.resolve())
    except ValueError:
        return ""  # outside the goal's folder: resolve_input refuses that
    parts = tuple(part.casefold() for part in inside.parts)
    if parts[:1] == (".agent-workflow",):
        ours = not (len(parts) == 4 and parts[1] == "goals" and parts[3] in AGENT_DOCUMENTS)
    else:
        ours = parts in ((".goals", "goal-state.json"), (".goals", "goal.md"))
    if not ours:
        return ""
    return (
        f"Input {raw}: this is one of Goals' own records, which Goals rewrites itself, so a "
        "proof that rests on it would go stale with no change to the work. Leave it out of "
        "`inputs` (then record the evidence again) and out of `--input`; a check can still "
        "read it. In a goal's folder only PLAN.md and REVIEW.md, which you write, can be inputs."
    )


#: `goals` run as a command: first, or after `;`, `&`, `|`, `(`, a backtick or a new line,
#: optionally after `!`, `NAME=value` settings, `uv run` or `python -m`, or by its path.
_RUNS_GOALS = re.compile(
    r"(?:^|[;&|(`\n])\s*(?:!\s*)?(?:\w+=\S*\s+)*"
    r"(?:uv\s+run\s+(?:-\S+\s+)*)?(?:python[\d.]*\s+-m\s+)?(?:\S*/)?goals(?=[\s;&|)`]|$)"
)
#: A file Goals rewrites as it works, named in a command.
_GOALS_RECORD = re.compile(
    r"\.agent-workflow\b.*\b(?:goal\.json|events\.jsonl|dashboard\.html|handoff\.md)\b"
    r"|\.goals/(?:goal\.md|goal-state\.json)",
    re.IGNORECASE | re.DOTALL,
)


def reads_goal_state(command: str) -> bool:
    """Whether a check asks about the goal's own state: it runs ``goals`` or reads a record.

    Such a check holds at one moment of the goal ("P2 is the current phase") and Goals
    changes what it reads by working, so running it again says nothing about the work.
    """
    return bool(_RUNS_GOALS.search(command) or _GOALS_RECORD.search(command))


def resolve_input(worktree: Path, raw: str) -> tuple[Path | None, str]:
    """The path inside ``worktree`` that ``raw`` names, or (None, why it can't be hashed)."""
    candidate = Path(raw)
    if candidate.is_absolute():
        return None, "absolute paths are not hashable"
    resolved = (worktree / candidate).resolve()
    try:
        resolved.relative_to(worktree.resolve())
    except ValueError:
        return None, "path escapes worktree"
    if not resolved.exists():
        return None, "missing"
    if not resolved.is_file():
        return None, "not a file"
    return resolved, ""


def text_sha256(text: str) -> str:
    """How a command or its output is named where the text itself must not be kept."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def input_hashes(worktree: Path, paths: list[str]) -> dict[str, str]:
    """``{path: sha256}`` for the inputs that can be read; any other has no entry."""
    hashes: dict[str, str] = {}
    for raw in paths:
        resolved, _ = resolve_input(worktree, raw)
        if resolved is None:
            continue
        try:
            hashes[raw] = file_sha256(resolved)
        except OSError:
            continue  # no hash, so the gate reports the check as stale
    return hashes


def stale_reason(check: Verification, worktree: Path) -> str:
    """Why a passing auto check's proof no longer counts, or "" when it still does."""
    if check.kind != "auto" or not (check.ran and check.passed):
        return ""
    for raw in check.inputs:
        recorded = check.input_sha256.get(raw)
        resolved, why = resolve_input(worktree, raw)
        if resolved is None:
            return f"input `{raw}` is {why}" if why == "missing" else f"input `{raw}`: {why}"
        try:
            current = file_sha256(resolved)
        except OSError:
            return f"input `{raw}` could not be read"
        if recorded is None:
            return f"input `{raw}` could not be read when the check ran"
        if current != recorded:
            return f"input `{raw}` changed since the check ran"
    return ""
