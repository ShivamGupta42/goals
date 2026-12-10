"""Keep the user guide to unattended runs (`docs/unattended-runs.md`) true to the code.

The guide quotes numbers and lists a person relies on: the default limits, the exit
codes, the options of `goals run`, what a session may run and what it gets from the
environment, and the file names the secrets check refuses. Each is checked against the
constant in `goals.run_command` that sets it, so a change to the code that the guide
does not follow fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

from typer.main import get_command

from goals import run_command
from goals.cli import app

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "unattended-runs.md"
FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
#: The options of `goals run` that are not about an unattended run.
NOT_UNATTENDED = {"--adapter", "--help"}


def _text() -> str:
    return GUIDE.read_text(encoding="utf-8")


def _rows() -> list[list[str]]:
    """Every table row of the guide, as its cells with the outer pipes dropped."""
    return [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in _text().splitlines() if line.lstrip().startswith("|")]


def _run_options() -> set[str]:
    run = get_command(app).commands["run"]
    return {opt for param in run.params if not getattr(param, "hidden", False)
            for opt in param.opts if opt.startswith("--")}


def test_limits_table_gives_the_code_defaults() -> None:
    rows = {row[2]: row for row in _rows() if len(row) == 3 and row[2].startswith("`--")}
    for name, value in run_command.DEFAULT_LIMITS.items():
        option = f"`--{name.replace('_', '-')}`"
        assert option in rows, f"the limits table has no row for {option}"
        default = rows[option][1]
        assert re.search(rf"(?<![\d.]){re.escape(f'{value:g}')}(?![\d.])", default), (
            f"the limits table gives {default!r} as the default of {option}; the code has "
            f"{value:g}")
    for option in ("`--max-usd`", "`--max-tokens`"):  # no default cap of either kind
        assert option in rows and rows[option][1].startswith("none"), option


def test_exit_code_table_lists_every_exit_code() -> None:
    listed = {int(row[0]) for row in _rows() if row and row[0].isdigit()}
    assert listed == set(run_command.EXIT_MEANINGS), (
        f"the exit code table lists {sorted(listed)}; the code has "
        f"{sorted(run_command.EXIT_MEANINGS)}")


def test_every_unattended_option_is_named_and_every_named_one_exists() -> None:
    text = _text()
    missing = sorted(opt for opt in _run_options() - NOT_UNATTENDED if f"`{opt}`" not in text
                     and f" {opt}" not in text)
    assert not missing, f"the guide never names these goals run options: {missing}"
    real = _run_options()
    unknown = []
    for block in FENCE_RE.findall(text):
        for line in block.splitlines():
            if "goals run" in line:
                unknown += [opt for opt in re.findall(r"(?<![\w-])--[a-z][a-z-]*", line)
                            if opt not in real]
    assert not unknown, f"commands in the guide use options goals run does not have: {unknown}"


def _commands(rules: tuple[str, ...]) -> list[str]:
    return [rule[len("Bash("):-len(":*)")] for rule in rules if rule.startswith("Bash(")]


def test_tool_lists_match_the_code() -> None:
    text = _text()
    missing = [command for command in _commands(run_command.ALLOWED_TOOLS)
               + _commands(run_command.DENIED_TOOLS) if f"`{command}`" not in text]
    assert not missing, f"the guide does not list these allowed or refused commands: {missing}"


def test_environment_and_secret_names_match_the_code() -> None:
    text = _text()
    names = (*run_command.BASE_ENV, *run_command.GOALS_ENV,
             *run_command.SECRET_FILE_PATTERNS, *run_command.NOT_SECRET_PATTERNS)
    missing = [name for name in names if f"`{name}`" not in text]
    assert not missing, f"the guide does not name: {missing}"
