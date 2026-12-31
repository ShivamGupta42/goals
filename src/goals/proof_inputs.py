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
import shlex
import unicodedata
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
    except (OSError, RuntimeError, ValueError):
        return ""  # outside the goal's folder, or not readable: resolve_input refuses that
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


_JSON = frozenset({"--json"})
_NONE: frozenset[str] = frozenset()
#: `goals` commands whose output comes from the goal's records, each with the options it may
#: carry: ``(flags, options that take a value)``. Commands that read the worktree or the
#: environment (check, validate, doctor, ...) are not here. Any other option, or any
#: operand, means the check is run again.
READ_ONLY_COMMANDS: dict[tuple[str, ...], tuple[frozenset[str], frozenset[str]]] = {
    ("status",): (_JSON, _NONE),
    ("next",): (_JSON | {"--full"}, frozenset({"--agent", "--adapter"})),
    ("brief",): (_JSON, _NONE),
    ("checkpoint", "current"): (_JSON, _NONE),
    ("checkpoint", "list"): (_NONE, _NONE),
    ("context", "show"): (_JSON, _NONE),
    ("lineage",): (_JSON, frozenset({"--event", "--phase"})),
    ("source", "list"): (_JSON, _NONE),
    ("assess", "journey"): (_JSON, frozenset({"--audience"})),
}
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
    changes what it reads by working, so running it again says nothing about the work; nor
    does it prove any. Anything that could also check the work (an unknown option, a file
    argument, a second command, a redirection, a substitution) is not one.
    """
    programs = _pipeline(command)
    if len(programs) not in (1, 2) or programs[0][0] != "goals":
        return False
    if not _is_read_only_call(programs[0][1:]):
        return False
    return len(programs) == 1 or _greps_only_its_input(programs[1])


def _is_read_only_call(words: list[str]) -> bool:
    size = next((n for n in (2, 1) if tuple(words[:n]) in READ_ONLY_COMMANDS), 0)
    if not size:
        return False
    flags, valued = READ_ONLY_COMMANDS[tuple(words[:size])]
    rest = iter(words[size:])
    for word in rest:
        if word in flags:
            continue
        name, has_value, _ = word.partition("=")
        if name not in valued:
            return False
        if not has_value and next(rest, "-").startswith("-"):
            return False  # no value where one is needed
    return True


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

    A leading `!` is left out; a `NAME=value` setting is not, since it can point a command
    at other files. It fails closed: text that a
    shell could read differently (a new line, any space but a space or tab, a control
    character, a `#` or a wildcard outside quotes, a substitution) gives [], and so does a
    second command, a redirection or a subshell.
    """
    if "`" in command or "$(" in command or any(_is_odd_character(c) for c in command):
        return []
    if _has_bare_special(command):
        return []
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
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
            return []  # `;`, `&&`, a redirection, a background job or a subshell
        else:
            programs[-1].append(token)
    first = programs[0]
    while first[:1] == ["!"]:
        first.pop(0)
    return programs if all(programs) else []


def _is_odd_character(char: str) -> bool:
    """A new line, another kind of space, or a control or invisible character."""
    return char not in " \t" and (char.isspace() or unicodedata.category(char)[0] in "CZ")


def _has_bare_special(command: str) -> bool:
    """A `#`, or a character the shell expands into other words, outside quotes."""
    quote, escaped = "", False
    for char in command:
        if char == "#" and not quote:
            return True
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


def path_problem(path: Path) -> str:
    """"" when there is something at ``path``, else "missing" or "cannot be read"."""
    try:
        if not path.exists():
            path.stat()  # from Python 3.14, exists() is False for a path it may not look at
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except (OSError, ValueError):
        return "cannot be read"
    return ""


def resolve_input(worktree: Path, raw: str) -> tuple[Path | None, str]:
    """The path inside ``worktree`` that ``raw`` names, or (None, why it can't be hashed).

    A path Python cannot look at (no permission, a symlink loop, a name too long, a NUL)
    "cannot be read": older Pythons raise there where newer ones return False.
    """
    try:
        candidate = Path(raw)
        if candidate.is_absolute():
            return None, "absolute paths are not hashable"
        resolved = (worktree / candidate).resolve()
        try:
            resolved.relative_to(worktree.resolve())
        except ValueError:
            return None, "path escapes worktree"
        problem = path_problem(resolved)
        if problem:
            return None, problem
        if not resolved.is_file():
            return None, "not a file"
    except (OSError, RuntimeError, ValueError):
        return None, "cannot be read"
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
