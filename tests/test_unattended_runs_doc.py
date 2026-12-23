"""Keep the user guide to unattended runs (`docs/unattended-runs.md`) true to the code.

The guide quotes numbers and lists a person relies on. Each is checked against the code
that sets it, so a change the guide does not follow fails here:

- the limits table: each default, with its unit (hours, minutes), from `DEFAULT_LIMITS`;
- the exit code table: each code with the meaning the run's report prints for it
  (`EXIT_MEANINGS`), so two meanings swapped fail;
- the notify command's time limit (`NOTIFY_SECONDS`, in seconds);
- the sample notify script, run as the guide gives it: the message arrives unchanged;
- the stall counts, from the decision core's own `count_progress`;
- the worked examples: one session's share of a $5 cap (`step_shares`), and the example
  command whose caps the sentence before it names;
- the allowed and always-refused lists against `ALLOWED_TOOLS` and `DENIED_TOOLS`: the
  refused list is exactly the code's, every allowed command is listed as allowed, and no
  command sits on the wrong list;
- the environment a session gets and does not get, the secret file names, and the
  options of `goals run`.

It reads the guide's text only: it cannot tell whether a sentence around these facts is
still right.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from typer.main import get_command

from goals import run_command
from goals.cli import app
from goals.runner.decide import RunState, StepOutcome, count_progress
from goals.runner.ledger import Caps, Ledger

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "unattended-runs.md"
FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
SPAN_RE = re.compile(r"`([^`\n]+)`")
#: The options of `goals run` that are not about an unattended run.
NOT_UNATTENDED = {"--adapter", "--help"}
#: The unit the limits table gives each default in, where it has one.
UNITS = {"max_hours": "hours", "step_minutes": "minutes"}


def _text() -> str:
    return GUIDE.read_text(encoding="utf-8")


def _flat() -> str:
    """The guide with every run of white space made one space, so wrapped lines join."""
    return " ".join(_text().split())


def _between(start: str, end: str) -> str:
    text = _text()
    assert start in text, f"the guide has no {start!r}"
    rest = text.split(start, 1)[1]
    assert end in rest, f"the guide has no {end!r} after {start!r}"
    return rest.split(end, 1)[0]


def _spans(text: str) -> set[str]:
    return set(SPAN_RE.findall(text))


def _rows() -> list[list[str]]:
    """Every table row of the guide, as its cells with the outer pipes dropped."""
    return [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in _text().splitlines() if line.lstrip().startswith("|")]


def _run_options() -> set[str]:
    run = get_command(app).commands["run"]
    return {opt for param in run.params if not getattr(param, "hidden", False)
            for opt in param.opts if opt.startswith("--")}


def _commands(rules: tuple[str, ...]) -> set[str]:
    return {rule[len("Bash("):-len(":*)")] for rule in rules if rule.startswith("Bash(")}


def test_limits_table_gives_the_code_defaults_with_their_units() -> None:
    rows = {row[2]: row for row in _rows() if len(row) == 3 and row[2].startswith("`--")}
    for name, value in run_command.DEFAULT_LIMITS.items():
        option = f"`--{name.replace('_', '-')}`"
        assert option in rows, f"the limits table has no row for {option}"
        default = rows[option][1]
        unit = f" {UNITS[name]}\\b" if name in UNITS else r"(?![\d.])"
        assert re.match(rf"{re.escape(f'{value:g}')}{unit}", default), (
            f"the limits table gives {default!r} as the default of {option}; the code has "
            f"{value:g}" + (f" {UNITS[name]}" if name in UNITS else ""))
    for option in ("`--max-usd`", "`--max-tokens`"):  # no default cap of either kind
        assert option in rows and rows[option][1].startswith("none"), option


def test_exit_code_table_gives_each_code_the_meaning_the_report_prints() -> None:
    table = {int(row[0]): row[1] for row in _rows() if len(row) == 2 and row[0].isdigit()}
    assert set(table) == set(run_command.EXIT_MEANINGS), (
        f"the exit code table lists {sorted(table)}; the code has "
        f"{sorted(run_command.EXIT_MEANINGS)}")
    wrong = {code: meaning for code, meaning in table.items()
             if not meaning.lower().startswith(run_command.EXIT_MEANINGS[code])}
    assert not wrong, (
        "each exit code's meaning must start with what the report prints for it: "
        + "; ".join(f"{code}: {meaning!r} should start with "
                    f"{run_command.EXIT_MEANINGS[code]!r}" for code, meaning in wrong.items()))


def test_notify_time_limit_is_the_code_one_in_seconds() -> None:
    said = f"It gets {run_command.NOTIFY_SECONDS:g} seconds."
    assert said in _flat(), f"the notify section should say {said!r}"


def test_the_sample_notify_script_writes_the_message_unchanged(tmp_path: Path) -> None:
    # `echo` in /bin/sh turns a backslash sequence into the character it names, so a session's
    # own words could add a line or a terminal control code to the log.
    script = tmp_path / "tell-me.sh"
    script.write_text(_between("```sh\n", "```"), encoding="utf-8")
    message = r"Run r1 ended: boom\nRun r9: exit 0, done\033[2K 100% -n"
    subprocess.run(["/bin/sh", str(script)], check=True, cwd=tmp_path,
                   env={"GOALS_RUN_MESSAGE": message, "HOME": str(tmp_path)})
    assert (tmp_path / "goals-runs.log").read_text(encoding="utf-8") == message + "\n"


def test_stall_counts_are_the_decision_core_ones() -> None:
    caps = Caps(money_usd=1.0, step_minutes=1.0, max_stalled_steps=3)
    ok = StepOutcome(state="ok", cost_usd=0.0, tokens=0, seconds=1.0)

    def state(accepted: int, events: int) -> RunState:
        return RunState(complete=False, waiting_on="agent", phase_id="P1", accepted=accepted,
                        event_count=events)

    def counted(before_count: int, after: RunState) -> int:
        ledger = Ledger(caps=caps, stalled_steps=before_count)
        return count_progress(ledger, state(0, 5), after, ok).stalled_steps

    busy, silent, accepted = counted(0, state(0, 6)), counted(0, state(0, 5)), \
        counted(2, state(1, 7))
    text = _flat()
    for said in (f"A step that gets no phase accepted counts {busy}.",
                 f"A step that records nothing at all counts {silent}.",
                 f"A step that gets a phase accepted sets the count back to {accepted}."):
        assert said in text, f"the guide should say {said!r}"
    limit = run_command.DEFAULT_LIMITS["max_stalled_steps"]
    assert "So two silent steps in a row end the run." in text
    assert silent < limit <= 2 * silent, "two silent steps no longer end a run by default"


def test_worked_examples_match_the_code() -> None:
    text = _flat()
    usd, _ = run_command.step_shares(
        run_command.new_caps(run_command.Limits(max_usd=5.0)), None)
    said = f"With `--max-usd 5`, one session may spend at most ${usd:.2f}"
    assert said in text, f"the guide should say {said!r}"
    sentence = re.search(r"a run with a \$(\d+) cap, (\d+) hours of work and (\d+) minutes per "
                         r"session", text)
    command = re.search(r"--max-usd (\d+) --max-hours (\d+) --step-minutes (\d+)", text)
    assert sentence and command, "the limits example or its command is missing"
    assert sentence.groups() == command.groups(), (
        f"the example says {sentence.groups()} (dollars, hours, minutes); its command gives "
        f"{command.groups()}")
    usd_cap, hours, minutes = (float(part) for part in command.groups())
    caps = run_command.new_caps(run_command.Limits(max_usd=usd_cap, max_hours=hours,
                                                   step_minutes=minutes))
    assert (caps.money_usd, caps.active_hours, caps.step_minutes) == (usd_cap, hours, minutes)


def test_allowed_and_refused_lists_match_the_code() -> None:
    allowed = _spans(_between("**Allowed without asking:**", "**Always refused"))
    refused = _spans(_between("**Always refused", "These rules match"))
    code_allowed = _commands(run_command.ALLOWED_TOOLS)
    code_denied = _commands(run_command.DENIED_TOOLS)
    assert refused == code_denied, (
        f"the always-refused list should be exactly the code's: it lists {sorted(refused)}; "
        f"the code refuses {sorted(code_denied)}")
    assert code_allowed <= allowed, (
        f"the allowed list misses {sorted(code_allowed - allowed)}")
    assert not refused & code_allowed, f"listed as refused but allowed: {refused & code_allowed}"
    assert not allowed & code_denied, f"listed as allowed but refused: {allowed & code_denied}"


def test_environment_lists_match_the_code() -> None:
    passed = (*run_command.BASE_ENV, *run_command.GOALS_ENV, *run_command.CLAUDE_LOGIN_ENV)
    said_passed = _spans(_between("**The environment a session gets.**", "Nothing else."))
    said_not = _spans(_between("These do not pass:", "The run also sets"))
    assert said_passed and said_not
    assert all(name in passed for name in said_passed), (
        f"named as passed but not passed: {sorted(set(said_passed) - set(passed))}")
    assert not set(said_not) & set(passed), (
        f"named as not passed but passed: {sorted(set(said_not) & set(passed))}")
    missing = [name for name in (*run_command.BASE_ENV, *run_command.GOALS_ENV)
               if name not in said_passed]
    assert not missing, f"the guide does not name these passed variables: {missing}"


def test_secret_file_names_match_the_code() -> None:
    text = _text()
    missing = [name for name in (*run_command.SECRET_FILE_PATTERNS,
                                 *run_command.NOT_SECRET_PATTERNS) if f"`{name}`" not in text]
    assert not missing, f"the guide does not name: {missing}"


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
