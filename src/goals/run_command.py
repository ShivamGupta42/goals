"""`goals run --unattended`: drive a goal with Claude Code sessions, one after another, with
nobody watching. Also `--resume`, `--reply`, `--stop` and `--status`.

    code = start_run(RunOptions(objective="add tags", limits=Limits(max_usd=5.0)),
                     cwd=Path.cwd(), environ=os.environ, out=print, err=print)

This is the first piece that can spend real money, so every check that can fail does so
before a session starts, with a plain message (exit 1, nothing spent). In order:

1. The options: `--max-usd` is required for a new run (the Claude Code agent needs a
   money budget, so a token cap alone is refused); every limit not typed takes its
   default from `DEFAULT_LIMITS`; a session's share of the money cap must reach one cent.
2. The goals plugin folder (`find_plugin_dir`), the `claude` program on the PATH the
   sessions get, and every `--pass-env` name set here.
3. The goal. An objective creates it first, with the engine's own start (`start_workflow`,
   the workspace rules of `goals start`, never a question). Otherwise
   `run_state.find_goal` picks it, and refuses when two unfinished goals make the choice
   unclear. Either way the run works in the goal's own folder (`goal_folder`), whatever
   folder the command was started in.
4. The goal's folder must be in a git repository, and hold no untracked secret file
   that git does not ignore (`untracked_secrets`).
5. The run: `GOALS_UNATTENDED=1` is set in this process (the loop refuses to start
   without it), SIGTERM and SIGHUP take the Ctrl-C path, and `run_loop.run_loop` runs with
   the Claude Code agent, `cleanup=stop_leftover_sessions`, `recover`, your `--reply` if
   you gave one, and `waiting_text` for the `waiting.md` a run that waits on you leaves.
6. A short report, and the loop's exit code.
7. Whatever that code, the `--notify-cmd` command, if given (`run_notify`): never saved,
   so `--resume` and `--reply` take it again, and never run inside a run's session.

Every number the owner approved is in `DEFAULT_LIMITS`; the tools and environment a
session gets are in `ALLOWED_TOOLS`, `DENIED_TOOLS`, `BASE_ENV`, `GOALS_ENV` and
`CLAUDE_LOGIN_ENV`.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

import goals
from goals.checkpoint_workflows import HOST_SESSION_ENV_VARS
from goals.empty_checks import is_empty_check, shown_command
from goals.gates import UNATTENDED_ENV
from goals.git_ops import find_git_root, git_in
from goals.run_claude import claude_agent, stop_leftover_session, stop_leftover_sessions
from goals.run_loop import (
    IN_RUN_ENV,
    LEDGER_NAME,
    RUNNER_STEP_ENV,
    RUNS_FOLDER,
    TRIPPED,
    Agent,
    RunResult,
    check_reply,
    check_run_id,
    run_loop,
)
from goals.run_state import find_goal, one_line, open_questions, other_asks, reply_route
from goals.runner.claude import stop_group
from goals.runner.decide import (
    EXIT_AGENT_ERROR,
    EXIT_CAP,
    EXIT_DONE,
    EXIT_NEEDS_YOU,
    EXIT_REFUSED,
    EXIT_STOPPED,
    EXIT_STUCK,
)
from goals.runner.ledger import Caps, Ledger, StepRecord, load_ledger
from goals.runner.lock import LockError, read_lock
from goals.runner.stop import STOP_NAME, request_stop, stop_requested
from goals.runtime import resolve_workspace
from goals.storage import EventStore, GoalsError
from goals.workflows import start_workflow

# --- The numbers and lists the owner approved --------------------------------------------

#: The limits a run gets for each one the person does not type. The owner approved every
#: number here; each can be changed for one run with the option named beside it. There is
#: no default money cap (`--max-usd` is required) and no default token cap (`--max-tokens`
#: is an optional extra one).
DEFAULT_LIMITS: Mapping[str, float] = {
    "max_hours": 4.0,  # --max-hours: total active work time of the run
    "step_minutes": 30.0,  # --step-minutes: the clock of one session
    "max_steps": 25,  # --max-steps: sessions in the run
    "max_failed_reviews": 3,  # --max-failed-reviews: on one phase, then the run gives up
    "max_stalled_steps": 3,  # --max-stalled-steps: the stall count that ends the run as stuck
    "step_share": 0.1,  # --step-share: of the money cap (and of a token cap) per session
}

#: The git commands a session may run without asking.
GIT_ALLOWED = ("add", "commit", "status", "diff", "log")
#: The tool rules a session may use without asking (the owner's list, in the rule syntax
#: the bench's BASE_TOOLS shows working). Editing files needs no rule: the session starter
#: runs every session with `--permission-mode acceptEdits`. `python3` is the same program
#: as `python` under the name the goal's handoff tells sessions to use.
ALLOWED_TOOLS = (
    "Bash(goals:*)",
    *(f"Bash(git {command}:*)" for command in GIT_ALLOWED),
    "Bash(uv:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(pytest:*)",
    "Bash(ls:*)", "Bash(cat:*)", "Skill",
)
#: Always refused, whatever `--allow` adds: a deny rule wins over an allow rule. A rule
#: only matches the command as it is written (`/usr/bin/curl` or `python -c` get past it),
#: which is one reason an unattended run is not a sandbox. The owner's list, and
#: `goals run`, the one goals command that can start agent sessions: a session that
#: started a run of its own would spend past this run's cap. The real guard against that
#: is `start_run` refusing wherever `GOALS_IN_RUN` or `GOALS_RUNNER_STEP` is set, as one is
#: in every step and everything a step starts; this rule is defence in depth.
DENIED_TOOLS = (
    "Bash(git push:*)", "Bash(gh:*)", "Bash(curl:*)", "Bash(wget:*)", "Bash(ssh:*)",
    "Bash(sudo:*)",
    # The owner's `rm -rf`, and the same command spelled other common ways. A rule matches
    # the text as written, so this is pattern matching, not a guarantee (`rm -r -v -f`).
    "Bash(rm -rf:*)", "Bash(rm -fr:*)", "Bash(rm -r -f:*)", "Bash(rm -f -r:*)",
    "Bash(rm -Rf:*)", "Bash(rm -fR:*)", "Bash(rm --recursive --force:*)",
    "Bash(goals run:*)",
)
#: The goal's event store, in its own folder: the log of everything recorded, the
#: person's replies included, its lock, the guard that a stale-lock takeover holds, and the
#: snapshot built from it. Sessions may not edit them with a file tool, so they cannot
#: forge a reply. The rest of the goal's folder stays writable: the handoff tells sessions
#: to write their evidence draft (`evidence-p1.json`) and keep `architecture.md` there.
EVENT_STORE_FILES = ("events.jsonl", "events.jsonl.lock", "events.jsonl.lock.takeover",
                     "goal.json")
#: Passed from this process's environment to every session, when set.
BASE_ENV = ("PATH", "HOME", "LANG", "TERM", "USER", "SHELL", "TMPDIR")
#: Goals' own folder setting, also passed when set: not a secret, and without it a
#: session's `goals` commands and hooks would use ~/.goals while the run uses another.
GOALS_ENV = ("GOALS_HOME",)
#: Claude Code's own login variables, also passed when set: what picks the account or
#: provider a session bills and how it reaches it. Each is a row of the Claude Code
#: environment variable reference (code.claude.com/docs/en/env-vars), except
#: ANTHROPIC_IDENTITY_TOKEN_FILE, which the authentication page
#: (code.claude.com/docs/en/authentication) says Claude Code reads for federation. A
#: claude.ai login needs none of them: it is kept under HOME (or CLAUDE_CONFIG_DIR).
#: General cloud credentials (AWS_*, GOOGLE_APPLICATION_CREDENTIALS) and regions are not
#: Claude's own, so they pass only when named with --pass-env.
CLAUDE_LOGIN_ENV = (
    # Anthropic API, a gateway, a profile, federation, the config folder
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID", "ANTHROPIC_WORKSPACE_ID",
    "ANTHROPIC_IDENTITY_TOKEN_FILE", "CLAUDE_CONFIG_DIR",
    # Amazon Bedrock, its Mantle endpoint, Claude Platform on AWS
    "CLAUDE_CODE_USE_BEDROCK", "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_BEDROCK_BASE_URL",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_USE_MANTLE",
    "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "CLAUDE_CODE_SKIP_MANTLE_AUTH",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "ANTHROPIC_AWS_API_KEY", "ANTHROPIC_AWS_BASE_URL",
    "ANTHROPIC_AWS_WORKSPACE_ID", "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH",
    # Google Cloud
    "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_VERTEX_PROJECT_ID", "ANTHROPIC_VERTEX_BASE_URL",
    "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "ANTHROPIC_GOOGLE_CLOUD_PROJECT", "ANTHROPIC_GOOGLE_CLOUD_LOCATION",
    "ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID", "ANTHROPIC_GOOGLE_CLOUD_BASE_URL",
    "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH",
    # Microsoft Foundry
    "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
    "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
    # A client certificate (mTLS)
    "CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY", "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
)
#: File names that usually hold a secret (matched on the name alone, in any case), and the
#: ones among them that do not (templates and public keys). A run refuses to start while
#: git neither tracks nor ignores such a file: a session could read it.
SECRET_FILE_PATTERNS = (".env", ".env.*", "*.env", ".envrc", ".netrc", ".npmrc", ".pypirc",
                        "credentials.json", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks",
                        "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*")
NOT_SECRET_PATTERNS = (".env.example", ".env.sample", ".env.template", "*.pub", "public.pem")

# --- Numbers the owner has not been asked about ------------------------------------------

#: How often, in seconds, a running session looks for a stop request. Not one of the
#: approved limits: it only sets how soon `--stop` reaches a session that is running.
POLL_SECONDS = 2.0
#: How long, in seconds, the `--notify-cmd` command may take before it and everything it
#: started are stopped, so a hung one cannot hold up the run's exit. An engineering value,
#: not approved as a limit: the owner has not been asked about it.
NOTIFY_SECONDS = 30.0

#: What the `--notify-cmd` command finds in its environment: the run's status line, its
#: exit code, and the path of `waiting.md` when the run wrote one.
NOTIFY_MESSAGE, NOTIFY_EXIT, NOTIFY_FILE = "GOALS_RUN_MESSAGE", "GOALS_RUN_EXIT", "GOALS_RUN_FILE"

#: What each exit code of a run means, for the report and the help text.
EXIT_MEANINGS = {
    EXIT_DONE: "the goal is complete",
    EXIT_REFUSED: "refused: no session was started",
    EXIT_NEEDS_YOU: "the goal needs you",
    EXIT_CAP: "a limit was reached",
    EXIT_STUCK: "the run is stuck",
    EXIT_AGENT_ERROR: "an agent or tool error",
    EXIT_STOPPED: "stopped by you",
}
#: `EXIT_REFUSED` (1, from the decision core): a run refused before any session started, a
#: reply that was not sent, or a `--stop` or `--status` that failed. Not 2, which means the
#: goal needs you.

#: Which option sets which cap, and what to call it in a message.
_CAP_OPTIONS = {
    "max_usd": ("money_usd", "--max-usd"),
    "max_tokens": ("tokens", "--max-tokens"),
    "max_hours": ("active_hours", "--max-hours"),
    "step_minutes": ("step_minutes", "--step-minutes"),
    "max_steps": ("max_steps", "--max-steps"),
    "max_failed_reviews": ("max_failed_reviews", "--max-failed-reviews"),
    "max_stalled_steps": ("max_stalled_steps", "--max-stalled-steps"),
}
_WHOLE = {"max_tokens", "max_steps", "max_failed_reviews", "max_stalled_steps"}
#: The most cents a float holds exactly (2**53): above it, a sum of cents loses some.
_MOST_CENTS = 2**53
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: The failures a check before the run can meet: the engine's, a bad value, the file
#: system, a git command.
_EXPECTED = (GoalsError, ValueError, OSError, subprocess.SubprocessError)
#: Characters a path may not hold to be named safely in an `Edit(...)` deny rule, whose
#: path is a gitignore pattern inside parentheses.
_PATTERN_CHARS = set("*?[]\\()!#")


@dataclass(frozen=True)
class Limits:
    """The limits the person typed; None for one not typed."""

    max_usd: float | None = None
    max_tokens: int | None = None
    max_hours: float | None = None
    step_minutes: float | None = None
    max_steps: int | None = None
    max_failed_reviews: int | None = None
    max_stalled_steps: int | None = None
    step_share: float | None = None

    def typed(self) -> dict[str, float]:
        return {f.name: getattr(self, f.name) for f in fields(self)
                if getattr(self, f.name) is not None}


@dataclass(frozen=True)
class RunOptions:
    """What `goals run --unattended` was asked to do."""

    objective: str | None = None
    goal_id: str | None = None
    run_id: str | None = None
    resume: bool = False
    limits: Limits = field(default_factory=Limits)
    model: str | None = None
    allow: tuple[str, ...] = ()
    pass_env: tuple[str, ...] = ()
    claude_bin: str = "claude"
    reply: str | None = None  # your answer: goes on with the run like --resume, sent first
    notify_cmd: str | None = None  # run when the run ends; never saved anywhere


Writer = Callable[[str], object]


# --- Limits ------------------------------------------------------------------------------


def check_limits(limits: Limits) -> None:
    """GoalsError for a typed limit that is not a usable number."""
    for name, value in limits.typed().items():
        option = "--step-share" if name == "step_share" else _CAP_OPTIONS[name][1]
        if name in _WHOLE:
            ok = isinstance(value, int) and not isinstance(value, bool) and value > 0
            kind = "a whole number above zero"
        else:
            ok = (isinstance(value, (int, float)) and not isinstance(value, bool)
                  and math.isfinite(value) and value > 0)
            kind = "a number above zero"
        if ok and name == "step_share" and value > 1:
            ok, kind = False, "a fraction above zero and at most 1"
        if not ok:
            raise GoalsError(f"{option} must be {kind}; got {value!r}")
        if name == "max_usd" and value * 100 > _MOST_CENTS:
            raise GoalsError(f"--max-usd {value:g} is too large to count in cents exactly (a "
                             "session's budget is given in whole cents); give a smaller cap")


def new_caps(limits: Limits) -> Caps:
    """The caps of a new run: what was typed, and the approved default for the rest.

    GoalsError when `--max-usd` is missing: a Claude Code session needs a money budget,
    so a token cap alone cannot bound a run.
    """
    check_limits(limits)
    if limits.max_usd is None:
        if limits.max_tokens is not None:
            raise GoalsError(
                "--max-tokens alone is not enough: every Claude Code session needs a money "
                "budget, so give a money cap too with --max-usd (for example --max-usd 5). "
                "--max-tokens then works as an extra cap.")
        raise GoalsError(
            "say how much the run may spend with --max-usd (for example --max-usd 5). There "
            "is no default money cap: the run starts sessions that you pay for.")
    pick = {name: getattr(limits, name) for name in _CAP_OPTIONS}
    for name, default in DEFAULT_LIMITS.items():
        if name in pick and pick[name] is None:
            pick[name] = default
    caps = Caps(**{_CAP_OPTIONS[name][0]: value for name, value in pick.items()})
    caps.validate()
    return caps


def step_shares(caps: Caps, share: float | None) -> tuple[float, int | None]:
    """What one session may spend at most: a share of the money cap and of a token cap.

    GoalsError when the money share is under one cent (the least a session's budget
    takes) or the token share under one token.
    """
    fraction = DEFAULT_LIMITS["step_share"] if share is None else share
    usd = caps.money_usd * fraction
    if usd < 0.01:
        raise GoalsError(
            f"one session may spend {fraction:g} of the ${caps.money_usd:g} cap, which is under "
            "one cent, the least a session's budget can be. Raise --max-usd or --step-share.")
    tokens = None
    if caps.tokens is not None:
        tokens = math.floor(caps.tokens * fraction)
        if tokens < 1:
            raise GoalsError(f"one session's share of the {caps.tokens}-token cap is under one "
                             "token. Raise --max-tokens or --step-share.")
    return usd, tokens


def check_resume_limits(limits: Limits, saved: Caps) -> None:
    """GoalsError when a typed limit differs from the one the run was started with."""
    check_limits(limits)
    differ = []
    for name, value in limits.typed().items():
        if name == "step_share":
            continue  # not saved with the run: a resumed run takes the one given
        cap, option = _CAP_OPTIONS[name]
        if getattr(saved, cap) != value:
            differ.append(f"{option} {value:g} (the run has {_shown(getattr(saved, cap))})")
    if differ:
        raise GoalsError(
            "a resumed run keeps the limits it started with, and these differ: "
            f"{'; '.join(differ)}. Leave them out to resume, or start a new run with a new "
            "--run-id and new limits.")


def _shown(value: object) -> str:
    if value is None:
        return "none"
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


# --- Tools, environment, plugin folder ---------------------------------------------------


def tool_rules(goal_folder: Path, goal_dir: Path, extra: Sequence[str] = (), *,
               work_folder: Path | None = None) -> tuple[list[str], list[str]]:
    """The allowed and denied tool rules for every session of a run.

    Allowed: `ALLOWED_TOOLS`, the approved git commands in the `git -C <goal folder>` form
    the goal's handoff tells sessions to use (a rule for `git add` does not match
    `git -C <folder> add`), and `extra` (`--allow`). Denied: `DENIED_TOOLS`, `git push` in
    that same form, and any edit of what the run trusts in the goal's own folder
    (`goal_dir`): everything under `runs/` (its ledgers, the lock, the stop file, the pid
    files) and the event store (`EVENT_STORE_FILES`). An `Edit` rule covers every tool
    that edits files; the `Write` rule is there too. Each folder is named in every
    spelling `_spellings` gives, also as reached from `work_folder`, the folder the
    session works in (git gives the goal's folders resolved; a session started in a
    folder reached through a symlink may name them through it). Defence in depth, not a
    sandbox: a session that may run Python can still write anywhere.
    GoalsError when a folder's path holds a character a rule cannot name plainly.
    """
    allowed, denied = list(ALLOWED_TOOLS), list(DENIED_TOOLS)
    for folder in _spellings(goal_folder, via=work_folder):
        prefix = git_in(folder)
        allowed += [f"Bash({prefix} {command}:*)" for command in GIT_ALLOWED]
        denied.append(f"Bash({prefix} push:*)")
    for folder in _spellings(goal_dir, via=work_folder):
        check_nameable(folder)
        targets = [f"{folder}/{RUNS_FOLDER}/**", *(f"{folder}/{name}" for name in
                                                   EVENT_STORE_FILES)]
        denied += [f"{tool}(/{target})" for target in targets for tool in ("Edit", "Write")]
    allowed += list(extra)
    return allowed, denied


def check_nameable(folder: Path) -> None:
    """GoalsError when a folder's path holds a character a deny rule cannot name plainly:
    its path is a gitignore pattern inside the parentheses of `Edit(...)`."""
    text = str(folder)
    if _PATTERN_CHARS & set(text) or any(not ch.isprintable() for ch in text):
        raise GoalsError(
            f"the folder {folder} has a character (one of {''.join(sorted(_PATTERN_CHARS))} "
            "or a control character) that a deny rule cannot name plainly, so sessions could "
            "not be kept from editing the goal's records. Move the repository to a plainer "
            "path.")


def _spellings(folder: Path, *, via: Path | None = None) -> list[Path]:
    """Every spelling of a folder a session may use: as given (made absolute), resolved,
    as reached from `via` (the nearest folder at or above `via` that resolves to one
    holding it), and on macOS the short form of a folder under /private (/var for
    /private/var, /tmp for /private/tmp), when it leads to the same place."""
    real = os.path.realpath(folder)
    found = [Path(os.path.abspath(folder)), Path(real)]
    if via is not None:
        here = Path(os.path.abspath(via))
        for above in (here, *here.parents):
            try:
                inside = Path(real).relative_to(os.path.realpath(above))
            except ValueError:
                continue
            found.append(above / inside if inside.parts else above)
            break
    for path in list(found):
        text = str(path)
        if text.startswith("/private/"):
            short = text[len("/private"):]
            if os.path.realpath(short) == os.path.realpath(text):
                found.append(Path(short))
    return list(dict.fromkeys(found))


def session_env(environ: Mapping[str, str], pass_env: Sequence[str] = ()) -> dict[str, str]:
    """The environment every session starts from: `BASE_ENV`, `GOALS_ENV`,
    `CLAUDE_LOGIN_ENV` and the names given with `--pass-env`, each only when set here.
    Nothing else.

    GoalsError for a `--pass-env` name that is not a variable name or is not set here.
    """
    for name in pass_env:
        if not _ENV_NAME.fullmatch(name):
            raise GoalsError(f"--pass-env {name!r} is not an environment variable name")
        if name not in environ:
            raise GoalsError(f"--pass-env {name}: {name} is not set here, so it cannot be passed "
                             "on. Set it, or leave the option out.")
    names = (*BASE_ENV, *GOALS_ENV, *CLAUDE_LOGIN_ENV, *pass_env)
    return {name: environ[name] for name in names if name in environ}


def find_plugin_dir(candidates: Sequence[Path] | None = None) -> Path:
    """The goals plugin folder: the one sessions load with `--plugin-dir`.

    Looked for, in order: the checkout this `goals` package runs from (a source checkout
    or an editable install), then the folder the installed package was built from, as
    its `direct_url.json` names it (the plugin's own installer builds it from the plugin
    folder). A folder counts only when `.claude-plugin/plugin.json` names the plugin
    `goals` and `hooks/hooks.json` is there. GoalsError when none does.
    """
    if candidates is None:
        candidates = [Path(goals.__file__).resolve().parents[2], *_installed_from()]
    for folder in candidates:
        if _is_goals_plugin(folder):
            return Path(folder).resolve()
    tried = ", ".join(str(folder) for folder in candidates) or "nothing"
    raise GoalsError(
        "cannot find the goals plugin folder (the one holding .claude-plugin/plugin.json and "
        f"hooks/hooks.json); looked in {tried}. Run goals from a checkout of its repository, "
        "or install it from one.")


def _installed_from() -> list[Path]:
    try:
        text = metadata.distribution("goals").read_text("direct_url.json")
        url = json.loads(text or "{}").get("url", "")
    except (metadata.PackageNotFoundError, ValueError, OSError, AttributeError):
        return []
    parsed = urlparse(url) if isinstance(url, str) else None
    if parsed is None or parsed.scheme != "file":
        return []
    return [Path(unquote(parsed.path))]


def _is_goals_plugin(folder: Path) -> bool:
    try:
        manifest = json.loads((Path(folder) / ".claude-plugin" / "plugin.json")
                              .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(manifest, dict) and manifest.get("name") == "goals"
            and (Path(folder) / "hooks" / "hooks.json").is_file())


def find_goals(env: Mapping[str, str]) -> str:
    """Where the `goals` the sessions will run is, on the PATH they get, or GoalsError. The
    plugin's hooks and the handoff call it; PYTHONPATH and VIRTUAL_ENV are not passed on."""
    found = shutil.which("goals", path=env.get("PATH", ""))
    if found is None:
        raise GoalsError("cannot find 'goals' on the PATH sessions get, and the plugin's hooks "
                         "and every step's instructions call it. Install goals, or put it on "
                         "your PATH.")
    return found


def find_claude(claude_bin: str, env: Mapping[str, str]) -> str:
    """The `claude` program as sessions will start it, or GoalsError when it is not there."""
    if os.sep in claude_bin or (os.altsep and os.altsep in claude_bin):
        if os.path.isfile(claude_bin) and os.access(claude_bin, os.X_OK):
            return claude_bin
        raise GoalsError(f"the claude program {claude_bin} is not there or cannot be run")
    if shutil.which(claude_bin, path=env.get("PATH", "")) is None:
        raise GoalsError(f"cannot find {claude_bin!r} on the PATH sessions get. Install Claude "
                         "Code, or put it on your PATH.")
    return claude_bin


# --- The secrets pre-flight --------------------------------------------------------------


def require_git(folder: Path) -> Path:
    """The root of the git repository `folder` is in, or GoalsError: a run needs one."""
    root = find_git_root(Path(folder))
    if root is None:
        raise GoalsError(
            f"{folder} is not in a git repository. An unattended run checks the goal's folder "
            "for secret files with git, and keeps its work on the goal's branch; run it in a "
            "git repository.")
    return root


def untracked_secrets(folder: Path) -> list[str]:
    """Files in `folder`'s git repository that git neither tracks nor ignores and whose name
    matches `SECRET_FILE_PATTERNS`, as paths from the repository's root.

    Reads `git status` and nothing else (with optional locks off, so it does not even
    refresh git's index). GoalsError when the folder is not in a git repository, or git
    fails: then nothing can be told about its files.
    """
    require_git(folder)
    done = subprocess.run(
        ["git", "-C", str(folder), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, check=False)
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", "replace").strip()
        raise GoalsError(f"git status failed in {folder} (exit code {done.returncode})"
                         + (f": {said}" if said else ""))
    found, entries = [], iter(done.stdout.split(b"\0"))
    for entry in entries:
        code, path = entry[:2], entry[3:].decode("utf-8", "surrogateescape")
        if code[:1] in (b"R", b"C"):
            next(entries, None)  # a rename or copy names the old path next
        if code == b"??" and _secret_name(path):
            found.append(path)
    return sorted(found)


def _secret_name(path: str) -> bool:
    name = path.rstrip("/").rsplit("/", 1)[-1].lower()
    return (any(fnmatchcase(name, pattern) for pattern in SECRET_FILE_PATTERNS)
            and not any(fnmatchcase(name, pattern) for pattern in NOT_SECRET_PATTERNS))


def check_secrets(folder: Path) -> None:
    """GoalsError naming each untracked secret file and how to deal with it."""
    found = untracked_secrets(folder)
    if not found:
        return
    root = require_git(folder)
    shown = ", ".join(str(root / path) for path in found[:5])
    more = f" (and {len(found) - 5} more)" if len(found) > 5 else ""
    key = (" A .key file that holds no private key (a Keynote deck, say) cannot be told apart "
           "by its name: move it, or accept the risk the same way."
           if any(path.lower().endswith(".key") for path in found) else "")
    raise GoalsError(
        f"{shown}{more} may hold a secret, by its name (an environment, credentials or private "
        "key file), and git neither tracks nor ignores it. A session can read any file in the "
        "folder, even one git ignores (cat is allowed), so move it out of the folder. To "
        "accept that risk instead, add it to .gitignore (or .git/info/exclude), then start "
        f"again.{key}")


# --- Signals -----------------------------------------------------------------------------


class Signals:
    """The signals a run received while `signals_as_ctrl_c` was open, by name, in order."""

    def __init__(self) -> None:
        self.received: list[str] = []

    def handle(self, signum, frame) -> None:  # noqa: ARG002 - a signal handler's signature
        self.received.append(signal.Signals(signum).name)
        if len(self.received) == 1:
            raise KeyboardInterrupt  # the first one stops the run; the rest wait for it

    @property
    def first(self) -> str | None:
        return self.received[0] if self.received else None


@contextmanager
def signals_as_ctrl_c(names: Sequence[str] = ("SIGINT", "SIGTERM", "SIGHUP")) -> Iterator[Signals]:
    """While it is open, the first SIGINT, SIGTERM or SIGHUP raises KeyboardInterrupt, the
    path Ctrl-C takes: the loop stops the running session, saves the step as left open and
    ends with exit 130. Every later one is only remembered: a second signal must not cut
    short the stopping of a session (one that ignores SIGTERM takes a wait, then SIGKILL),
    or the session would be left running. The handlers there before are put back
    afterwards. A signal this system lacks (SIGHUP on Windows) is skipped."""
    seen = Signals()
    before = {}
    for name in names:
        number = getattr(signal, name, None)
        if number is not None:
            before[number] = signal.signal(number, seen.handle)
    try:
        yield seen
    finally:
        for number, handler in before.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


def _named(reason: str, seen: Signals) -> str:
    """The loop's reason, naming the signal the run got when it was not Ctrl-C (SIGINT)."""
    if seen.first is None or seen.first == "SIGINT":
        return reason
    return reason.replace("interrupted by you (Ctrl-C)", f"interrupted by {seen.first}")


# --- Run ids, the clock, session ids -----------------------------------------------------


def new_run_id(now: datetime, token: str) -> str:
    """A run id from the time (UTC) and a short random token: `20261207-101500-3f2a9c`."""
    return f"{now.astimezone(timezone.utc):%Y%m%d-%H%M%S}-{token}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token() -> str:
    return secrets.token_hex(3)


def _clock() -> str:
    return _now().isoformat(timespec="seconds")


def _session_id() -> str:
    return str(uuid.uuid4())


def recover_session(step: StepRecord, folder: Path) -> str | None:
    """`run_loop`'s recover hook: stop the session a step a crash left open may still run."""
    return stop_leftover_session(folder, step.session_id)


# --- Runs of a goal: stop and status -----------------------------------------------------


def runs_folder(goal_dir: Path) -> Path:
    return Path(goal_dir) / RUNS_FOLDER


def list_runs(goal_dir: Path) -> list[str]:
    """The run ids of a goal that have a ledger (no symlinks), in name order."""
    runs = runs_folder(goal_dir)
    if not runs.is_dir() or runs.is_symlink():
        return []
    return sorted(entry.name for entry in runs.iterdir()
                  if entry.is_dir() and not entry.is_symlink()
                  and (entry / LEDGER_NAME).is_file() and not (entry / LEDGER_NAME).is_symlink())


def pick_run(goal_dir: Path, run_id: str | None, *, doing: str) -> str:
    """The run named, or the goal's only run. GoalsError when there is none, or several and
    none was named: the run to act on is never guessed."""
    runs = list_runs(goal_dir)
    if run_id is not None:
        if run_id not in runs:
            raise GoalsError(f"goal {goal_dir.name} has no run {run_id!r}"
                             + (f"; its runs: {', '.join(runs)}" if runs else ""))
        return run_id
    if not runs:
        raise GoalsError(f"goal {goal_dir.name} has no unattended run to {doing} yet")
    if len(runs) > 1:
        raise GoalsError(f"goal {goal_dir.name} has {len(runs)} runs: {', '.join(runs)}. Name "
                         f"the one to {doing} with --run-id.")
    return runs[0]


def ask_to_stop(goal_dir: Path) -> str:
    """Leave the stop file in the goal's runs folder and say plainly what that does."""
    runs = runs_folder(goal_dir)
    path = request_stop(runs, "asked with goals run --stop")
    try:
        owner = read_lock(runs)
    except LockError as exc:
        return (f"Left the stop file {path}. The goal's lock cannot be read ({exc}), so whether "
                "a run is going is not known; a run going now stops before its next step.")
    if owner is None:
        return (f"Left the stop file {path}, but no run holds this goal's lock now. The next "
                "unattended start on this goal will stop at once (exit 130) and remove the "
                f"file. To take the request back, remove {path}.")
    return (f"Asked the run to stop: left {path}. The run holding the lock (pid {owner.pid} on "
            f"{owner.host}) stops its session within about {POLL_SECONDS:g} seconds and ends "
            "with exit 130, then removes the file. The step it stops is charged its whole "
            "allotment, since a stopped session's cost is never known.")


def status_text(goal_dir: Path, run_id: str | None = None) -> str:
    """What `--status` prints: each run (or the one named), the lock and the stop file.
    Reads only; never takes the lock."""
    runs = runs_folder(goal_dir)
    ids = [pick_run(goal_dir, run_id, doing="show")] if run_id else list_runs(goal_dir)
    lines = [f"Goal: {goal_dir.name}"]
    if not ids:
        lines.append(f"No unattended run of this goal yet (no ledger under {runs}).")
    for name in ids:
        lines += _run_lines(name, runs / name / LEDGER_NAME)
    spent = spend_line(goal_dir, "All runs")
    if spent:
        lines.append(spent)
    lines.append(f"Lock: {_lock_text(runs)}")
    lines.append(f"Stop file: {_stop_text(runs)}")
    return "\n".join(lines)


def spend_line(goal_dir: Path, which: str, *, leave_out: str | None = None) -> str | None:
    """What the goal's runs (all but `leave_out`) spent against their caps, or None when
    there are none. Each plain start gets a whole new cap, so a run started again and
    again shows here. Shown only: it is no limit."""
    spent = caps = 0.0
    count = unreadable = 0
    for name in list_runs(goal_dir):
        if name == leave_out:
            continue
        try:
            ledger = load_ledger(runs_folder(goal_dir) / name / LEDGER_NAME)
        except (ValueError, OSError, RecursionError):
            unreadable += 1
            continue
        count += 1
        spent += ledger.spent_usd
        caps += ledger.caps.money_usd or 0.0
    if not count and not unreadable:
        return None
    line = (f"{which} on this goal spent ${spent:.2f} of their caps (${caps:.2f} in all, "
            f"{_counted(count, 'run')})")
    if unreadable:
        line += f"; {_counted(unreadable, 'ledger')} could not be read"
    return line


def _run_lines(run_id: str, path: Path) -> list[str]:
    try:
        ledger = load_ledger(path)
    except (ValueError, OSError, RecursionError) as exc:
        return [f"Run {run_id}: its ledger {path} cannot be read ({type(exc).__name__})"]
    lines = [f"Run {run_id}", *(f"  {line}" for line in ledger_lines(ledger))]
    step = ledger.open_step()
    if step is not None:
        lines.append(f"  Step {step.number} is open: it is running now, or a run that ended "
                     "early left it, and the next start charges it its whole allotment.")
    ended = ledger.stop_reason or "not saved yet (running now, or it ended without saving why)"
    lines += [f"  Why it last ended: {ended}", f"  Ledger: {path}"]
    return lines


def ledger_lines(ledger: Ledger) -> list[str]:
    """Steps, spend, tokens and active time, each against its cap; then each step that left
    processes running, naming their group. Only the number is printed, never a step's text,
    and no command: a session can write to the ledger."""
    caps = ledger.caps
    lines = [f"Steps: {ledger.steps}" + (f" of {caps.max_steps}" if caps.max_steps else ""),
             f"Spent: ${ledger.spent_usd:.2f}"
             + (f" of ${caps.money_usd:.2f}" if caps.money_usd is not None else "")]
    if caps.tokens is not None:
        lines.append(f"Tokens: {ledger.tokens_used} of {caps.tokens}")
    hours = ledger.active_seconds / 3600
    lines.append(f"Active time: {hours:.2f} h"
                 + (f" of {caps.active_hours:g} h" if caps.active_hours is not None else ""))
    for step in ledger.records:
        group = step.left_running
        if isinstance(group, int) and not isinstance(group, bool) and group > 1:
            lines.append(f"Step {step.number} left processes running in process group {group}: "
                         "look at that group by hand and stop what belongs to the session.")
    return lines


def _lock_text(runs: Path) -> str:
    try:
        owner = read_lock(runs)
    except LockError as exc:
        return f"cannot be read: {exc}"
    if owner is None:
        return "not held: no run is going"
    return f"held by pid {owner.pid} on {owner.host}, since {owner.started_at}"


def _stop_text(runs: Path) -> str:
    if stop_requested(runs):
        return (f"yes, {runs / STOP_NAME}: the run stops before its next step, or the next "
                "start stops at once")
    return "none"


# --- The run -----------------------------------------------------------------------------


NOT_A_SANDBOX = """\
Warning: an unattended run is not a sandbox.
- Each session runs on this computer as you. Allowing python already allows any code: it
  can read what you can read and reach the network. The denied commands are stopped
  only when typed plainly.
- For any project whose files you would not give to someone you do not know, run it
  in a disposable copy (a fresh clone, or a machine you can wipe).
- Its changes land on the goal's own branch for you to review and merge. The run itself
  pushes nothing."""


@dataclass
class _Plan:
    """Everything the run needs, settled before it starts."""

    folder: Path
    goal_dir: Path
    run_id: str
    caps: Caps | None  # None: a resumed run uses its saved caps
    shares: tuple[float, int | None]


def start_run(
    options: RunOptions,
    *,
    cwd: Path,
    environ: Mapping[str, str],
    out: Writer,
    err: Writer,
    make_agent: Callable[..., Agent] | None = None,
    loop: Callable[..., RunResult] = run_loop,
    now: Callable[[], datetime] = _now,
    token: Callable[[], str] = _token,
    clock: Callable[[], str] = _clock,
    new_session_id: Callable[[], str] = _session_id,
    plugin_dir: Path | None = None,
) -> int:
    """`goals run --unattended`, `--resume` and `--reply`: check, prepare, run the loop, report.

    Returns the loop's exit code, or `EXIT_REFUSED` (1) when the run was refused before
    any session started, 130 when a signal arrived outside a step. Never raises for an
    expected failure: every one is a plain message on `err`. Then, whatever that exit code,
    runs the `--notify-cmd` command (`run_notify`), unless this is inside a run's session.
    """
    ended = _Ended()
    code = _start_run(options, cwd=cwd, environ=environ, out=out, err=err,
                      make_agent=make_agent, loop=loop, now=now, token=token, clock=clock,
                      new_session_id=new_session_id, plugin_dir=plugin_dir, ended=ended)
    if (options.notify_cmd is not None and options.notify_cmd.strip() and not _inside(environ)
            and not _in_agent_shell(environ)):
        try:  # SIGTERM and SIGHUP take the Ctrl-C path here too, so the command is stopped
            with signals_as_ctrl_c():
                run_notify(options.notify_cmd, code=code, message=ended.message or f"exit {code}",
                           waiting=ended.waiting, environ=environ, err=err)
        except KeyboardInterrupt:
            err("Interrupted before the notify command started; it was not run, and the run's "
                "exit code is unchanged.")
    return code


@dataclass
class _Ended:
    """How `_start_run` ended, for the notify command."""

    message: str = ""  # the run's status line
    waiting: Path | None = None  # the waiting.md it wrote


def _start_run(options: RunOptions, *, cwd: Path, environ: Mapping[str, str], out: Writer,
               err: Writer, make_agent: Callable[..., Agent] | None,
               loop: Callable[..., RunResult], now: Callable[[], datetime],
               token: Callable[[], str], clock: Callable[[], str],
               new_session_id: Callable[[], str], plugin_dir: Path | None,
               ended: _Ended) -> int:
    make_agent = make_agent or claude_agent
    created: list[tuple[str, Path]] = []  # the goal an objective created, once it exists
    try:
        session = _check_before_the_goal(options, environ)
        err(NOT_A_SANDBOX)
        plugin = plugin_dir or find_plugin_dir()
        claude_bin = find_claude(options.claude_bin, session)
        goals_bin = find_goals(session)
        plan = _plan(options, cwd=Path(cwd), out=out, now=now, token=token, created=created)
        snapshot = EventStore(plan.goal_dir).snapshot()
        allowed, denied = tool_rules(Path(snapshot.topology.worktree_path), plan.goal_dir,
                                     options.allow, work_folder=Path(cwd))
        agent = make_agent(model=options.model, allowed_tools=allowed, denied_tools=denied,
                           base_env=session, plugin_dir=plugin, add_dir=plan.folder,
                           claude_bin=claude_bin, poll_seconds=POLL_SECONDS)
    except _EXPECTED as exc:
        err(f"Refused: {exc}{_created_note(created)}")
        ended.message = f"goals run was refused before any session started: {exc}"
        return EXIT_REFUSED
    except KeyboardInterrupt:
        err(f"Stopped before the run started; no session was started.{_created_note(created)}")
        ended.message = "goals run was stopped before the run started; no session was started"
        return EXIT_STOPPED
    except Exception as exc:  # noqa: BLE001 - a plain message, never a traceback
        err(f"Refused: an unexpected error before any session started ({type(exc).__name__}: "
            f"{exc}){_created_note(created)}")
        ended.message = (f"goals run was refused before any session started: an unexpected "
                         f"error ({type(exc).__name__})")
        return EXIT_REFUSED
    out(_header(plan, options, goals_bin))
    os.environ[UNATTENDED_ENV] = "1"  # the loop reads the goal as its sessions do
    seen = Signals()
    run = f"Run {plan.run_id} on goal {plan.goal_dir.name}"

    def waiting(goal_dir: Path, ledger: Ledger) -> str:
        return waiting_text(goal_dir, ledger, plan.folder, plan.run_id, options)

    try:
        with signals_as_ctrl_c() as seen:
            result = loop(plan.folder, agent, run_id=plan.run_id, caps=plan.caps, clock=clock,
                          new_session_id=new_session_id, goal_id=plan.goal_dir.name,
                          allotment_usd=plan.shares[0], allotment_tokens=plan.shares[1],
                          cleanup=stop_leftover_sessions, recover=recover_session,
                          reply=options.reply, waiting=waiting)
    except KeyboardInterrupt:
        err(f"Stopped by {seen.first or 'a signal'} between steps. The lock was given back; "
            f"`goals run --status` from {plan.folder} shows where the run stands.")
        ended.message = f"{run}: exit {EXIT_STOPPED}, stopped by {seen.first or 'a signal'}"
        return EXIT_STOPPED
    except Exception as exc:  # noqa: BLE001 - a plain message, never a traceback
        err(f"The run failed: an unexpected error ({type(exc).__name__}: {exc}). The lock was "
            f"given back; `goals run --status` from {plan.folder} shows where it stands.")
        ended.message = (f"{run}: exit {EXIT_AGENT_ERROR}, the run failed: an unexpected "
                         f"error ({type(exc).__name__})")
        return EXIT_AGENT_ERROR
    if seen.first is not None:
        result = replace(result, decision=replace(
            result.decision, reason=_named(result.decision.reason, seen)))
        if len(seen.received) > 1:
            err(f"Signals received: {', '.join(seen.received)}. The first stopped the run; the "
                "rest were ignored while it stopped its session.")
    out(end_report(result, plan.goal_dir, plan.folder, plan.run_id, options))
    code = result.exit_code
    ended.message = (f"{run}: exit {code}, {EXIT_MEANINGS.get(code, 'unknown')}: "
                     f"{result.decision.reason}")
    ended.waiting = result.waiting_path
    return code


def _inside(environ: Mapping[str, str]) -> list[str]:
    """The variables that mark a run's session set in `environ`, if any."""
    return [name for name in (IN_RUN_ENV, RUNNER_STEP_ENV) if environ.get(name)]


#: What Claude Code sets in its sessions' shells: the session's id (`HOST_SESSION_ENV_VARS`)
#: and `CLAUDECODE`.
AGENT_SHELL_ENV = (*HOST_SESSION_ENV_VARS, "CLAUDECODE")


def _in_agent_shell(environ: Mapping[str, str]) -> list[str]:
    """The variables of `AGENT_SHELL_ENV` set in `environ`, if any."""
    return [name for name in AGENT_SHELL_ENV if environ.get(name)]


def _check_before_the_goal(options: RunOptions, environ: Mapping[str, str]) -> dict[str, str]:
    """The checks that need no goal; the sessions' environment."""
    inside = _inside(environ)
    if inside:
        raise GoalsError(
            f"{' and '.join(inside)} {'is' if len(inside) == 1 else 'are'} set, so this is "
            "inside a run's session (or something it started). A session may not start or "
            "resume a run of its own: it would spend past the run's cap. --status and --stop "
            "still work here.")
    # A convenience check against an agent typing the command by accident: the caller
    # controls its environment, so a session that clears the variable passes it. The checks
    # that hold are the tripwire after each step and the goal's lock.
    host = _in_agent_shell(environ)
    if host:
        raise GoalsError(
            f"{host[0]} is set, so this runs in an agent's shell (a Claude Code session). An "
            "agent there could start a run, or answer one as if it were you: start, resume and "
            "answer runs from a terminal of your own. --status and --stop still work here.")
    if options.resume and options.objective:
        raise GoalsError("--resume continues a run of an existing goal; it takes no objective")
    if options.reply is not None:
        if options.objective is not None:
            raise GoalsError("--reply answers a run of an existing goal; it takes no objective")
        try:
            check_reply(options.reply)
        except ValueError as exc:
            raise GoalsError(f"--reply: {exc}") from exc
    if options.notify_cmd is not None and not options.notify_cmd.strip():
        raise GoalsError("--notify-cmd is empty; leave it out, or give the command to run when "
                         "the run ends")
    if options.objective is not None and options.goal_id is not None:
        raise GoalsError("give an objective (a new goal) or --goal (an existing one), not both")
    if options.objective is not None and not options.objective.strip():
        raise GoalsError("the objective is empty")
    if options.run_id is not None:
        check_run_id(options.run_id)
    if options.model is not None and not options.model.strip():
        raise GoalsError("--model is empty; leave it out to let Claude Code pick")
    for rule in options.allow:
        if not rule.strip() or rule.startswith("-"):
            raise GoalsError(f"--allow {rule!r} is not a tool rule (an empty one, or one starting "
                             "with '-', which claude would read as a flag)")
    if options.resume or options.reply is not None:
        check_limits(options.limits)
    else:
        step_shares(new_caps(options.limits), options.limits.step_share)
    return session_env(environ, options.pass_env)


def _plan(options: RunOptions, *, cwd: Path, out: Writer, now: Callable[[], datetime],
          token: Callable[[], str], created: list[tuple[str, Path]]) -> _Plan:
    """Find or create the goal, check its folder, and settle the run id, caps and shares.
    A goal an objective creates is added to `created` at once, so a refusal after it can
    say the goal exists."""
    if options.objective is not None:
        folder, goal_dir = _create_goal(options.objective, cwd, out)
        created.append((goal_dir.name, folder))
        check_secrets(folder)
    else:
        goal_dir = find_goal(cwd, options.goal_id)
        folder = goal_folder(goal_dir)
        check_secrets(folder)
    if options.resume or options.reply is not None:
        run_id = pick_run(goal_dir, options.run_id, doing="resume")
        path = runs_folder(goal_dir) / run_id / LEDGER_NAME
        try:
            ledger = load_ledger(path)
        except (ValueError, OSError, RecursionError) as exc:
            raise GoalsError(f"the run's ledger {path} cannot be read ({type(exc).__name__})") \
                from exc
        if (ledger.stop_reason or "").startswith(TRIPPED):
            raise GoalsError(
                f"run {run_id} was stopped by the reply check: a reply was recorded that the run "
                "did not deliver, so it may not be yours, and the run is not started again. "
                "It asked the questions again and reopened the phases itself, as far as its "
                f"reason says. Check the replies in {goal_dir / 'events.jsonl'}. If one that is "
                "not yours still counts, put the "
                "question to you again (`goals checkpoint record <phase> <checkpoint> --status "
                "needs_user`: replies recorded before that stop counting). Then start a new run "
                "with a new --run-id: it counts replies recorded before it starts as already "
                "there, and its header shows what earlier runs spent.")
        saved = ledger.caps
        check_resume_limits(options.limits, saved)
        return _Plan(folder, goal_dir, run_id, None, step_shares(saved, options.limits.step_share))
    caps = new_caps(options.limits)
    run_id = options.run_id or new_run_id(now(), token())
    check_run_id(run_id)
    if os.path.lexists(runs_folder(goal_dir) / run_id):
        raise GoalsError(f"goal {goal_dir.name} already has a run {run_id}. Resume it with "
                         f"--resume --run-id {run_id}, or pick another --run-id.")
    return _Plan(folder, goal_dir, run_id, caps, step_shares(caps, options.limits.step_share))


def _create_goal(objective: str, cwd: Path, out: Writer) -> tuple[Path, Path]:
    """Create the goal as `goals start` does with no question asked; its folder and goal dir.

    Refuses first, creating nothing, where the run could not go on: outside git, or (for a
    goal worked in place) a folder holding a secret file.
    """
    root = require_git(cwd)
    for folder in _spellings(root, via=cwd):  # the goal's folders will be here, or beside it
        check_nameable(folder)
    plan = resolve_workspace(cwd, requested="auto")
    if plan.mode == "in_place":
        check_secrets(cwd)
    report = start_workflow(objective, cwd, workspace="auto")
    topology = report.snapshot.topology
    goal_dir = find_goal(Path(topology.worktree_path), report.snapshot.goal_id)
    folder = goal_folder(goal_dir)
    out(f"Created goal {report.snapshot.goal_id} in {folder}"
        + (f" (branch {topology.branch})" if topology.branch else ""))
    if report.left_behind:
        out("Not copied into the new worktree (untracked here): "
            + ", ".join(report.left_behind[:5]) + (" ..." if len(report.left_behind) > 5 else ""))
    return folder, goal_dir


def goal_folder(goal_dir: Path) -> Path:
    """The goal's own working folder: the one holding `.agent-workflow/goals/<goal id>/`, as
    the engine's lookup found it (the repository's root for a goal worked in place, the
    worktree the engine made otherwise). Every session works there, whatever folder the
    command was started in: the handoff, the evidence file and the git rules all name it."""
    return Path(goal_dir).parents[2]


def _created_note(created: list[tuple[str, Path]]) -> str:
    """For a refusal after an objective created its goal: that the goal exists, and how to
    start it once the problem is fixed (the objective would now create a second one)."""
    if not created:
        return ""
    goal_id, folder = created[0]
    return (f" The goal {goal_id} was created in {folder} before this was found. Once it is "
            f"fixed, start it from there with: cd {shlex.quote(str(folder))} && goals run "
            f"--unattended --goal {goal_id} and your limits.")


def _header(plan: _Plan, options: RunOptions, goals_bin: str) -> str:
    caps = plan.caps
    lines = [f"Run {plan.run_id} on goal {plan.goal_dir.name}, in {plan.folder}"
             + (" (resumed, with the limits it started with)" if caps is None else "")]
    if caps is not None:
        lines.append(f"Limits: ${caps.money_usd:g}"
                     + (f", {caps.tokens} tokens" if caps.tokens is not None else "")
                     + f", {caps.active_hours:g} h of work, {caps.step_minutes:g} min per "
                     f"session, {_counted(caps.max_steps, 'session')}, "
                     f"{_counted(caps.max_failed_reviews, 'failed review')} on a phase, "
                     f"{_counted(caps.max_stalled_steps, 'stalled step')}")
    usd, tokens = plan.shares
    lines.append(f"One session may spend at most ${usd:.2f}"
                 + (f" and {tokens} tokens" if tokens is not None else "")
                 + f"; model: {options.model or 'Claude Code picks'}")
    where = shlex.quote(str(plan.folder))
    earlier = spend_line(plan.goal_dir, "Earlier runs", leave_out=plan.run_id)
    if earlier:
        lines.append(f"{earlier}. This run's cap is on top of that.")
    lines.append(f"Sessions run goals from {goals_bin}")
    lines.append(f"From a second terminal: cd {where} && goals run --stop  (or --status)")
    return "\n".join(lines)


def _counted(number: int, thing: str) -> str:
    return f"{number} {thing}" + ("" if number == 1 else "s")


def end_report(result: RunResult, goal_dir: Path, folder: Path, run_id: str,
               options: RunOptions | None = None) -> str:
    """The short report a run ends with. A run that can go on gets the whole command for
    it, with the options this run was given that are not saved with it."""
    code = result.exit_code
    lines = [f"Run {run_id} ended: {result.decision.reason}",
             f"Exit {code}: {EXIT_MEANINGS.get(code, 'unknown')}"]
    if result.ledger is not None:
        lines += ledger_lines(result.ledger)
    if result.ledger_path is not None:
        lines.append(f"Ledger: {result.ledger_path}")
    if result.waiting_path is not None:
        lines.append(f"What is asked, and how to answer: {result.waiting_path}")
    if code == EXIT_DONE:
        lines += check_lines(goal_dir)
    tripped = result.decision.reason.startswith(TRIPPED)
    can_go_on = result.ledger is not None and code in (EXIT_NEEDS_YOU, EXIT_AGENT_ERROR,
                                                       EXIT_STOPPED) and not tripped
    if tripped:
        lines.append("This run is not started again: check the replies, as the reason above "
                     "says, then start a new run (a new --run-id).")
    elif can_go_on and _under_a_cent_left(result.ledger):
        cap = result.ledger.caps.money_usd
        lines.append(f"Less than one cent is left under this run's ${cap:g} cap, too little"
                     " for a session's budget, so resuming it cannot start a session: start a new "
                     "run (a new --run-id) with a new cap.")
    elif can_go_on:
        command = resume_command(folder, goal_dir.name, run_id, options or RunOptions())
        route = _route(goal_dir, result.ledger) if code == EXIT_NEEDS_YOU else None
        if route is not None and route.kind == "attended":
            where = (f"claude --resume {route.session_id} in that folder" if route.session_id
                     else "a session in that folder")
            lines.append(f"The goal waits on you, but the run cannot take a reply: {route.why}. "
                         f"Answer in an attended session ({where}, or in the project), then go "
                         f"on with: {command}")
        elif code == EXIT_NEEDS_YOU:
            lines.append("The goal waits on you. Answer with --reply as the file above says, or "
                         "answer it in an attended session in that folder (`goals check` shows "
                         f"the question), then go on with: {command}")
        else:
            lines.append(f"To go on: {command}")
        lines.append("--step-share, --model, --allow and --pass-env are not saved with the run, "
                     "so give them again (the command above repeats the ones this run had); "
                     "its limits are saved.")
        if options is not None and options.notify_cmd is not None:
            lines.append("--notify-cmd is never saved, and not repeated here: give it again if "
                         "you want it.")
    elif code in (EXIT_CAP, EXIT_STUCK):
        lines.append("A run's limits are fixed when it starts: to go on, start a new run with "
                     "new limits.")
    return "\n".join(lines)


def _route(goal_dir: Path, ledger: Ledger):
    """Where a reply to the goal would go (`reply_route`), or None when that cannot be read:
    the report must not fail on a read."""
    try:
        return reply_route(goal_dir, {r.session_id for r in ledger.records if r.session_id})
    except Exception:  # noqa: BLE001 - the report must not fail on a read
        return None


def _under_a_cent_left(ledger: Ledger) -> bool:
    """Whether the money cap leaves less than the one cent a session's budget needs."""
    caps = ledger.caps
    return caps.money_usd is not None and caps.money_usd - ledger.spent_usd < 0.01


def resume_command(folder: Path, goal_id: str, run_id: str, options: RunOptions) -> str:
    """The command that goes on with a run, with the options that are not saved with it
    (never `--notify-cmd`: it is never saved or shown)."""
    return _command(folder, ["--unattended", "--resume"], goal_id, run_id, options)


def reply_command(folder: Path, goal_id: str, run_id: str, options: RunOptions) -> str:
    """The command that answers a run waiting on you, with `<your answer>` for your words."""
    return _command(folder, ["--reply", "<your answer>"], goal_id, run_id, options)


def _command(folder: Path, how: list[str], goal_id: str, run_id: str,
             options: RunOptions) -> str:
    parts = ["goals", "run", *how, "--run-id", run_id, "--goal", goal_id]
    if options.limits.step_share is not None:
        parts += ["--step-share", f"{options.limits.step_share:g}"]
    if options.model is not None:
        parts += ["--model", options.model]
    for rule in options.allow:
        parts += ["--allow", rule]
    for name in options.pass_env:
        parts += ["--pass-env", name]
    if options.claude_bin != "claude":
        parts += ["--claude-bin", options.claude_bin]
    return f"cd {shlex.quote(str(folder))} && " + " ".join(shlex.quote(part) for part in parts)


def waiting_text(goal_dir: Path, ledger: Ledger, folder: Path, run_id: str,
                 options: RunOptions) -> str:
    """What `waiting.md` says when a run ends waiting on you: what is asked (each question in
    the words it was put to you, then the brief's other items for you, leaving out the
    questions you already answered and the brief's notes to the agent), how to answer it,
    and how to go on.

    `--reply` is offered only where the run would take it (`run_state.reply_route`);
    otherwise it says why not and to answer in an attended session. The text the goal
    holds is flattened to one line each, with no backticks, which makes it harder to pose as a
    command. The file sits in the run's folder, so nothing secret goes in it: never the
    `--notify-cmd` command.
    """
    snapshot = EventStore(goal_dir).snapshot()
    sessions = {record.session_id for record in ledger.records if record.session_id}
    route = reply_route(goal_dir, sessions)
    lines = [f"# Run {run_id} waits on you", "",
             f"Goal {snapshot.goal_id}: {one_line(snapshot.objective)}", f"Folder: {folder}", "",
             "## What is asked", ""]
    for question in open_questions(snapshot):  # in the words it was put to you
        lines.append(f"- {one_line(question.question)}")
        if question.detail:
            lines.append(f"  {one_line(question.detail)}")
    for action in other_asks(snapshot):
        lines.append(f"- {one_line(action.title)}: {one_line(action.plain_summary)}")
        if action.why_it_matters:
            lines.append(f"  Why it matters: {one_line(action.why_it_matters)}")
        if action.source == "decision" and action.suggested_reply:  # the brief's own advice
            lines.append(f"  Suggested reply: {one_line(action.suggested_reply)}")
    lines += ["", "## How to answer", ""]
    if route.kind == "attended":
        where = (f"claude --resume {route.session_id} in {folder}" if route.session_id
                 else f"a session in {folder}")
        lines += [f"The run cannot take your answer: {route.why}. Answer in an attended "
                  f"session ({where}, or in the project), then go on with the command below.",
                  ""]
    else:
        goes = (f"goes to the session that asked ({route.session_id}), where Goals records it "
                "as your answer" if route.kind == "resume" else
                "goes to a new session, told to record it (no session asked this)")
        lines += [f"Your answer {goes}, and the run goes on. Put your words in place of "
                  "<your answer>:", "", "    " + reply_command(folder, goal_id=snapshot.goal_id,
                                                               run_id=run_id, options=options),
                  "", "Or answer in an attended session in that folder, then go on with the "
                  "command below.", ""]
    lines += ["## To go on once it is answered", "",
              "    " + resume_command(folder, snapshot.goal_id, run_id, options), "",
              "The commands repeat the options not saved with the run (--step-share, --model, "
              "--allow, --pass-env). --notify-cmd is never saved anywhere: give it again if you "
              "want it.", ""]
    return "\n".join(lines)


def encodable(text: str, encoding: str | None) -> str:
    """`text` as `encoding` can carry it: a character it cannot encode, or encodes into
    bytes it cannot decode again (euc_kr does that for U+3164), is shown as an ASCII escape
    (`\\xb7`, `\\u3164`, `\\U0001f600`, `\\ud800`); every other character stays as it is, so
    what the encoding can carry is printed byte for byte. None means UTF-8. A name Python
    does not know as a text encoding, or an encoding that cannot carry even the escapes,
    gives the text in ASCII escapes alone.

    The run's reason holds text from a session (Claude Code's own words, such as
    "Not logged in \u00b7 Please run /login"), so it may hold a character the terminal or
    the filesystem encoding of this machine lacks. Writing it raised UnicodeEncodeError,
    which ended the report before the notify command ran. Everything that prints it, or
    hands it to a command, goes through here. The escape is not "?" or U+FFFD: some
    encodings cannot encode that, and an escape keeps what the character was."""
    name = encoding or "utf-8"
    if _carries(text, name):
        return text
    shown: dict[str, str] = {}
    for ch in set(text):
        shown[ch] = ch if _carries(ch, name) else _escaped(ch)
    fitted = "".join(shown[ch] for ch in text)
    try:
        fitted.encode(name)
    except (UnicodeError, LookupError):  # not even the escapes fit
        return _escaped(text)
    return fitted


def _carries(text: str, name: str) -> bool:
    """Whether the encoding turns `text` into bytes and those bytes back into `text`."""
    try:
        return text.encode(name).decode(name) == text
    except (UnicodeError, LookupError):
        return False


def _escaped(text: str) -> str:
    return text.encode("ascii", errors="backslashreplace").decode("ascii")


def run_notify(command: str, *, code: int, message: str, waiting: Path | None,
               environ: Mapping[str, str], err: Writer) -> None:
    """Run the `--notify-cmd` command once a run has ended, as you typed it, through the shell.

    Its environment holds only `BASE_ENV` and `GOALS_ENV` (from `environ`, when set) and
    the run's end: `GOALS_RUN_MESSAGE` (its status line), `GOALS_RUN_EXIT` (its exit code)
    and `GOALS_RUN_FILE` (the `waiting.md` it wrote, only then): not Claude Code's login
    variables, not `--pass-env` ones, nothing else. Nothing goes on its command line, and
    its stdin is closed. It gets its own process group; after `NOTIFY_SECONDS`, or on
    Ctrl-C, that whole group is stopped (SIGTERM, then SIGKILL). A command that cannot
    start, fails or is stopped is said on `err`; the run's exit code never changes. The
    message goes in as the filesystem encoding can carry it (`encodable`): a command that
    could not be given its environment would not start.
    """
    env = {name: environ[name] for name in (*BASE_ENV, *GOALS_ENV) if name in environ}
    env.update({NOTIFY_MESSAGE: encodable(message, sys.getfilesystemencoding()),
                NOTIFY_EXIT: str(code)})
    if waiting is not None:
        env[NOTIFY_FILE] = str(waiting)
    unchanged = "the run's exit code is unchanged"
    try:
        proc = subprocess.Popen(command, shell=True, env=env, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    except (OSError, ValueError) as exc:
        err(f"The notify command could not be started ({type(exc).__name__}); {unchanged}.")
        return
    try:
        try:
            done = proc.wait(timeout=NOTIFY_SECONDS)
        except subprocess.TimeoutExpired:
            _stop_notify(proc)
            err(f"The notify command did not end within {NOTIFY_SECONDS:g} s, so it and "
                f"everything it started were stopped; {unchanged}.")
            return
    except KeyboardInterrupt:
        _stop_notify(proc)
        err(f"Interrupted while the notify command ran; it was stopped, and {unchanged}.")
        return
    if done != 0:
        err(f"The notify command failed (exit code {done}); {unchanged}.")


def _stop_notify(proc: subprocess.Popen) -> None:
    """Stop the notify command's group; a second interrupt meanwhile only waits for it."""
    try:
        stop_group(proc)
    except KeyboardInterrupt:  # raised only once the group is gone
        pass


def check_lines(goal_dir: Path) -> list[str]:
    """The checks the engine ran on each phase, so a person can spot one that proves nothing."""
    try:
        snapshot = EventStore(goal_dir).snapshot()
    except Exception as exc:  # noqa: BLE001 - the report must not fail on a read
        return [f"The goal's checks could not be read ({type(exc).__name__})."]
    lines = []
    for phase in snapshot.phases:
        for check in phase.evidence.verifications if phase.evidence else []:
            if check.kind != "auto" or not check.ran:
                continue
            note = "passed" if check.passed else "failed"
            if is_empty_check(check.command):
                note += ", but it always succeeds, so it proves nothing"
            lines.append(f"  {phase.phase_id} {check.covers}: `{shown_command(check.command)}` "
                         f"({note})")
    if not lines:
        return ["The engine ran no checks on this goal: look at what proves it is done."]
    return ["Checks the engine ran (look for any that prove nothing):", *lines]


def stop_or_status(*, stop: bool, cwd: Path, goal_id: str | None, run_id: str | None,
                   out: Writer, err: Writer) -> int:
    """`--stop` or `--status` on the goal in `cwd` (or `--goal`). Exit 0, or 1 with a reason."""
    try:
        goal_dir = find_goal(Path(cwd), goal_id)
        if stop:
            if run_id is not None:
                raise GoalsError("--stop asks whatever run holds the goal's lock to stop; it "
                                 "takes no --run-id")
            out(ask_to_stop(goal_dir))
        else:
            out(status_text(goal_dir, run_id))
    except _EXPECTED as exc:
        err(f"Refused: {exc}")
        return EXIT_REFUSED
    return 0
