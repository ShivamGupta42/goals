"""Spot a check command that can never fail, so it proves nothing.

Goals runs each ``auto`` check itself and records the real exit code. That only
means something when the command *can* fail. ``true``, ``echo ok`` and
``pytest || true`` always exit 0, so a check made of them passes whatever the
work looks like.

``is_empty_check`` reads the command text and nothing else: no model, no file,
no process, and it is never stored. Callers compute it whenever they read a
check (the gate under ``GOALS_UNATTENDED``, ``goals check``, the brief, and the
review and accept output), so no saved format carries it.

The rule is deliberately narrow. It flags only commands built from:

- an always-succeeding word: ``true``, ``:``, ``/bin/true``, ``exit 0``;
- ``echo`` or ``printf`` on its own;
- a test of a plain constant: ``test 1``, ``[ 1 ]``;
- any of those joined with ``;``, ``&&`` or ``||``;
- or anything at all whose last part always exits 0 (``|| true``, ``; true``, a new
  line then ``true``; also ``:``, ``exit 0`` and ``echo`` or ``printf`` alone), which
  makes every check before it always pass;
- or a chain an earlier part already decided: after ``true ||`` the shell skips the
  next part, so ``true || false`` exits 0 (a lone ``&`` in the skipped part ends that).

The last two do not apply when an earlier part could end the command first
(``set -e``, ``exit 1``, also after a lone ``&``). Parts after an ``exit 0`` that always
runs are not read at all.

A command with a pipe, a redirect, a subshell, a backtick or ``$(...)`` is never
flagged, unless it ends that way or the shell skips that part. Unknown commands,
scripts and test runners are never flagged. A rule about run time or missing output is
deliberately not included.

This module imports nothing from ``goals``: the bench judge loads it by file
path so it always runs the code beside the bench.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Sequence
from itertools import takewhile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from goals.models import Verification

#: Words that exit 0 whatever they are given.
_ALWAYS_ZERO = frozenset({"true", ":", "/bin/true", "/usr/bin/true"})
#: Words that print and exit 0.
_PRINTERS = frozenset(
    {"echo", "printf", "/bin/echo", "/bin/printf", "/usr/bin/echo", "/usr/bin/printf"}
)
#: The one-argument form of ``test`` and ``[`` is true for any non-empty word.
_CONSTANT = re.compile(r"[\w.+-]+")
_CLOSERS = {"[": "]", "[[": "]]"}
#: A lone ``&``: not part of ``>&``, ``<&``, ``&>`` or ``|&``.
_BACKGROUND = re.compile(r"(?<![<>&|])&(?![>&])")
_SHOWN_COMMAND = 60
_WARNINGS_SHOWN = 3

#: Words that open or close a block, or hand the shell to another program: after one of
#: them a later `exit 0` may not run.
_BLOCK_WORDS = frozenset(
    "if then elif else fi for select while until do done case esac { } function exec".split()
)

#: One piece of a command: the separator before it, its text, and whether it holds
#: anything that makes its exit status depend on more than the words themselves
#: (a pipe, a redirect, a subshell, a backtick, ``$(``).
_Part = tuple[str, str, bool]


def is_empty_check(command: str) -> bool:
    """True when this check command always succeeds, so a pass proves nothing."""
    parts = _split(command)
    if not parts:
        return False
    parts = _reachable(parts)
    return _ends_in_zero(parts) and not _can_stop_early(parts)


def empty_checks(verifications: Iterable[Verification]) -> list[Verification]:
    """The automatic checks among ``verifications`` whose command proves nothing."""
    return [v for v in verifications if v.kind == "auto" and is_empty_check(v.command)]


def shown_command(command: str) -> str:
    """The command as one short line that is safe inside a Markdown code span."""
    text = " ".join(command.replace("`", "'").split())
    if len(text) > _SHOWN_COMMAND:
        text = text[: _SHOWN_COMMAND - 1] + "…"
    return text


def empty_check_line(check: Verification) -> str:
    """Plain sentence for a watched run: which check, and why it proves nothing."""
    return (
        f"Warning: check {check.verification_id} (covers {check.covers or 'nothing'}) runs "
        f"`{shown_command(check.command)}`, which always succeeds, so it proves nothing. "
        "Replace it with a command that fails when the work is wrong."
    )


def empty_check_warnings(checks: Sequence[Verification], limit: int = _WARNINGS_SHOWN) -> list[str]:
    """One warning line per check, cut to ``limit`` lines plus a count of the rest."""
    lines = [empty_check_line(check) for check in checks[:limit]]
    if len(checks) > limit:
        lines.append(
            f"Warning: {len(checks) - limit} more check(s) always succeed too, so they prove nothing."
        )
    return lines


def _reachable(parts: list[_Part]) -> list[_Part]:
    """The parts up to the first `exit 0` that always runs: nothing after it can.

    It always runs when it starts the command or follows `;` or a new line, no earlier part
    could hold it in a block, a subshell, a heredoc or a pipe, and the rest of its `&&` /
    `||` list is plain commands (a `&` there would send it to the background). When in
    doubt the command is read whole.
    """
    for index, (separator, text, opaque) in enumerate(parts):
        if separator not in {"&&", "||"} and not opaque and _tokens(text) == ["exit", "0"]:
            rest = takewhile(lambda part: part[0] in {"&&", "||"}, parts[index + 1 :])
            if all(not other_opaque and not _may_hold(other) for _, other, other_opaque in rest):
                return parts[: index + 1]
        if _may_hold(text):
            break
    return parts


def _may_hold(text: str) -> bool:
    """True when what follows this part could be inside it, so it may not run."""
    tokens = _tokens(text)
    if not tokens or _BLOCK_WORDS.intersection(tokens):
        return True
    return "(" in text or "<" in text or text.endswith("|")


def _ends_in_zero(parts: list[_Part]) -> bool:
    """True when the exit status is provably 0, reading left to right as a shell does."""
    zero = False  # False means unknown
    for separator, text, opaque in parts:
        if separator == "||" and zero:
            # Skipped. A lone `&` ends the list, though, and what follows it still runs.
            # `_split` marks a part with a bare `&` opaque; elsewhere the `&` is only text.
            zero = not (opaque and _BACKGROUND.search(text))
        elif separator != "&&" or zero:
            zero = not opaque and _is_trivial(text)
    return zero


def _can_stop_early(parts: list[_Part]) -> bool:
    """True when something before the last part could end the command with a failure.

    A trailing `|| true` or `; true` decides the exit status only if the command gets that
    far. Two forms stop it first: an `exit` or `return` that is not `exit 0`
    (`pytest || exit 1; x || true`), and a failing step while `set -e` is on
    (`set -e; pytest; lint || true`). Only the first word of a part counts, so
    `pytest -k exit || true` is still flagged. `set +e` turns it off again. A step joined
    to the next by `&&` or `||` does not trigger `set -e`. A lone `&` sends the whole
    `&&` or `||` list before it to the background, where `exit`, `return` and `set` cannot
    reach the command: in such a part only the words after its last lone `&` count. A step
    the shell skips, `||` after a `set` or a command that cannot fail, cannot stop it.
    """
    errexit = outside = False  # outside: `set -e` as the current `&&` / `||` list began
    stops = False  # an `exit` or `return` in the current list
    succeeded = False  # the step before is known to have exited 0
    for index, (separator, text, opaque) in enumerate(parts[:-1]):
        if separator not in {"&&", "||"}:
            if stops:
                return True
            outside = errexit
        # `_split` does not cut at a lone `&`, so one part can hold several commands.
        marks = list(_BACKGROUND.finditer(text)) if opaque else []
        # An escaped `&` starts nothing. Nor does one whose rest does not parse (it sits in
        # quotes) or closes more than it opens (it sits in `(...)` or backticks).
        starts = [text[m.end() :] for m in marks if text[: m.start()][-1:] != "\\"]
        foreground = next(
            (
                rest
                for rest in reversed(starts)
                if _tokens(rest) and rest.count(")") <= rest.count("(") and not rest.count("`") % 2
            ),
            text,
        )
        if foreground != text:
            errexit, stops = outside, False
        tokens = _tokens(foreground)
        word = tokens[0] if tokens else ""
        skipped = separator == "||" and succeeded
        succeeded = skipped or word == "set" or (not opaque and _is_trivial(text))
        if word == "set":
            errexit = _errexit_after_set(tokens[1:], errexit)
        elif word in {"exit", "return"}:
            stops = stops or tokens[1:] != ["0"]
        elif errexit and not skipped and parts[index + 1][0] in {";", "\n"}:
            if not _is_trivial(foreground):
                return True
    return stops


def _errexit_after_set(args: list[str], errexit: bool) -> bool:
    """Whether `set -e` is on after `set <args>`; `-e`, `-eu` and `-o errexit` turn it on."""
    skip_next = False
    for position, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if len(arg) < 2 or arg[0] not in "+-" or arg.startswith("--"):
            continue
        flags = arg[1:]
        if "e" in flags:
            errexit = arg[0] == "-"
        if "o" in flags:
            option = args[position + 1] if position + 1 < len(args) else ""
            skip_next = bool(option)
            if option == "errexit":
                errexit = arg[0] == "-"
    return errexit


def _is_trivial(text: str) -> bool:
    """One simple command that cannot fail."""
    tokens = _tokens(text)
    if not tokens:
        return False
    word = tokens[0]
    if word in _ALWAYS_ZERO or word in _PRINTERS or tokens == ["exit", "0"]:
        return True
    if word == "test":
        return len(tokens) == 2 and _CONSTANT.fullmatch(tokens[1]) is not None
    closer = _CLOSERS.get(word)
    if closer:
        return (
            len(tokens) == 3
            and tokens[2] == closer
            and _CONSTANT.fullmatch(tokens[1]) is not None
        )
    return False


def _tokens(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:  # an unbalanced quote: not something to judge
        return []


def _split(command: str) -> list[_Part]:
    """Cut a command at ``;``, newlines, ``&&`` and ``||`` outside quotes.

    Returns an empty list for anything that does not parse the plain way (an open
    quote, a separator with nothing on one side), so the caller flags nothing.
    """
    command = command.strip()
    parts: list[_Part] = []
    separator, buffer, opaque = "", [], False
    quote = ""
    i, size = 0, len(command)

    def close(next_separator: str) -> bool:
        nonlocal separator, buffer, opaque
        text = "".join(buffer).strip()
        if text:
            parts.append((separator, text, opaque))
        elif not (parts and separator in {";", "\n"}):
            return False  # nothing between two separators, or nothing before the first
        separator, buffer, opaque = next_separator, [], False
        return True

    while i < size:
        char = command[i]
        following = command[i + 1] if i + 1 < size else ""
        if quote:
            buffer.append(char)
            if char == "\\" and quote == '"' and following:
                buffer.append(following)
                i += 2
                continue
            if char == quote:
                quote = ""
            elif quote == '"' and (char == "`" or (char == "$" and following == "(")):
                opaque = True
            i += 1
            continue
        if char == "\\" and following:
            buffer.append(" " if following == "\n" else char + following)
            i += 2
            continue
        if char in "'\"":
            quote = char
            buffer.append(char)
        elif char == "#" and (not buffer or buffer[-1].isspace()):
            while i < size and command[i] != "\n":
                i += 1
            continue
        elif char in ";\n":
            if not close(char):
                return []
        elif char == "&" and following == "&" or char == "|" and following == "|":
            if not close(char + following):
                return []
            i += 2
            continue
        else:
            if char in "|&<>()`" or (char == "$" and following == "("):
                opaque = True
            buffer.append(char)
        i += 1
    if quote:
        return []
    if not close(""):
        return []
    return parts
