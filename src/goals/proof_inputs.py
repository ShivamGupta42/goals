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
import shlex
from pathlib import Path

from goals.empty_checks import split_command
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


#: `goals` commands that record nothing: a check made of one only asks about the goal.
READ_ONLY_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("status",), ("check",), ("next",), ("brief",), ("issues",), ("metrics",),
    ("merge-check",), ("validate",), ("lineage",), ("doctor",), ("dashboard",),
    ("context", "show"), ("capability", "check"), ("checkpoint", "current"),
    ("checkpoint", "list"), ("decision", "brief"), ("decision", "explain"),
    ("assess", "journey"), ("architecture", "show"), ("architecture", "brief"),
    ("architecture", "check"), ("source", "list"), ("source", "freshness"), ("user", "show"),
    ("user", "digest"), ("skills", "list"), ("skills", "preflight"), ("memory", "suggest"),
    ("permission", "check"),
)  # fmt: skip
#: Options that make one of them write or run something.
_WRITING_OPTIONS = frozenset({"--rerun", "--refresh"})
#: The `grep` options that only change how the piped text is matched. Any other may name a
#: file (`-f`, `-r`) or take a value that would be read as the pattern.
_GREP_LETTERS = frozenset("qivxwcEFGPnosa")
_GREP_WORDS = frozenset({
    "--quiet", "--silent", "--ignore-case", "--invert-match", "--line-regexp", "--word-regexp",
    "--count", "--extended-regexp", "--fixed-strings", "--basic-regexp", "--perl-regexp",
    "--only-matching", "--line-number", "--no-messages", "--text",
})  # fmt: skip
_OPERATOR_CHARS = frozenset("();<>|&")


def reads_goal_state(command: str) -> bool:
    """Whether a check only asks Goals about the goal: one read-only ``goals`` call,
    optionally piped into one ``grep`` that is given nothing but the pattern.

    Such a check holds at one moment of the goal ("P2 is the current phase") and Goals
    changes what it reads by working, so running it again says nothing about the work.
    Anything that could also check the work (a file argument, a second command, `&&`, a
    redirection, a substitution) is not one, and is run again.
    """
    programs = _pipeline(command)
    if len(programs) not in (1, 2) or programs[0][0] != "goals":
        return False
    words = programs[0][1:]
    known = tuple(words[:1]) in READ_ONLY_COMMANDS or tuple(words[:2]) in READ_ONLY_COMMANDS
    if not known or any(word.split("=")[0] in _WRITING_OPTIONS for word in words):
        return False
    return len(programs) == 1 or _greps_only_its_input(programs[1])


def _greps_only_its_input(words: list[str]) -> bool:
    if words[0] != "grep":
        return False
    operands, options_over = 0, False
    for word in words[1:]:
        if options_over or word == "-" or not word.startswith("-"):
            operands += 1
        elif word == "--":
            options_over = True
        elif word.startswith("--"):
            if word not in _GREP_WORDS:
                return False
        elif not set(word[1:]) <= _GREP_LETTERS:
            return False
    return operands == 1  # the pattern, and no file


def _pipeline(command: str) -> list[list[str]]:
    """The words of each program of a command that is one plain pipeline, or [] for any other.

    Comments, a leading `!` and `GOALS_...=value` settings are left out. A second command,
    a redirection, a subshell, a substitution or a word the shell would expand gives [].
    """
    if "`" in command or "$(" in command:
        return []
    parts = split_command(command)  # cuts at ; && || and new lines, and drops comments
    if len(parts) != 1 or _expands(parts[0][1]):
        return []
    lexer = shlex.shlex(parts[0][1], posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    programs: list[list[str]] = [[]]
    for token in tokens:
        if token == "|":
            programs.append([])
        elif token and set(token) <= _OPERATOR_CHARS:
            return []  # a redirection, a background job or a subshell
        else:
            programs[-1].append(token)
    first = programs[0]
    while first and (first[0] == "!" or re.match(r"GOALS_[A-Z_]*=", first[0])):
        first.pop(0)
    return programs if all(programs) else []


def _expands(text: str) -> bool:
    """Whether the shell could turn a bare word of ``text`` into other words, such as files."""
    quote, escaped = "", False
    for char in text:
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in "*?[{$~":
            return True
    return False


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
