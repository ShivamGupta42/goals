"""Start one headless Claude Code session and report how it ended.

    result = run_session(SessionRequest(prompt=..., cwd=..., ...))

The session runs as `claude -p ... --output-format stream-json`, in its own
process group, with its record saved to `log_path` as it goes (stderr beside it,
with the suffix `.stderr`). When the clock runs out, the session and every
process it started are stopped.

Standard library only, and no import from the rest of `goals`: the test bench
loads this file by its path, so that it always runs the copy in its own checkout.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

#: How a session ended, checked in this order: the clock ran out; it never
#: started (no `system/init` record); it hit its budget; it ended with an error
#: or without a result record; it finished.
State = Literal["finished", "budget_hit", "timed_out", "error", "didnt_start"]


@dataclass
class SessionRequest:
    prompt: str
    cwd: Path
    model: str
    plugin_dir: Path
    add_dir: Path
    allowed_tools: Sequence[str]
    budget_usd: float
    timeout_seconds: float
    log_path: Path
    env: dict[str, str] | None = None  # None: the session inherits this process's environment
    resume_id: str | None = None
    note: str | None = None  # appended to the system prompt
    claude_bin: str = "claude"


@dataclass
class SessionResult:
    state: State
    session_id: str | None
    cost_usd: float | None
    models_used: list[str] = field(default_factory=list)
    exit_code: int | None = None
    seconds: float = 0.0
    detail: str | None = None


def build_command(req: SessionRequest) -> list[str]:
    """The argument list for one headless session. Run without a shell, so no alias applies."""
    cmd = [
        str(req.claude_bin), "-p", req.prompt,
        "--model", req.model,
        "--setting-sources", "project,local",
        "--plugin-dir", str(req.plugin_dir),
        "--add-dir", str(req.add_dir),
        "--permission-mode", "acceptEdits",
        "--permission-prompts", "none",
        "--max-budget-usd", f"{req.budget_usd:.2f}",
    ]
    if req.resume_id:
        cmd += ["--resume", req.resume_id]
    if req.note:
        cmd += ["--append-system-prompt", req.note]
    cmd += ["--allowedTools", *req.allowed_tools]
    cmd += ["--output-format", "stream-json", "--verbose", "--include-hook-events"]
    return cmd


def stop_group(proc: subprocess.Popen) -> None:
    """Stop a session and every process it started: they all share its process group."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):  # nothing left that can be signalled
            break
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


def read_jsonl(path: Path) -> list[dict]:
    """The JSON objects in a file, one per line. Lines that are not one are skipped."""
    rows = []
    if path.is_file():
        # Split on "\n" only: a log line may hold other line-separator characters.
        for line in path.read_text(errors="replace").split("\n"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def session_ending(records: list[dict]) -> dict:
    """How one session record (stream-json) says it started and ended.

    Keys: started, session_id, model, claude_code_version (from the last
    `system/init` record); ended (the result subtype), cost_usd, models_used,
    budget_hit (from the last result record); error (set by any result record
    that is an error other than the budget, and never cleared).
    """
    end = {"started": False, "session_id": None, "model": None, "claude_code_version": None,
           "ended": None, "error": None, "budget_hit": False, "cost_usd": None,
           "models_used": []}
    for record in records:
        kind, subtype = record.get("type"), record.get("subtype")
        if kind == "system" and subtype == "init":
            end.update(started=True, session_id=record.get("session_id"),
                       model=record.get("model"),
                       claude_code_version=record.get("claude_code_version"))
        elif kind == "result":
            end["ended"] = subtype
            end["cost_usd"] = record.get("total_cost_usd")
            end["models_used"] = sorted(record.get("modelUsage") or {})
            end["budget_hit"] = subtype == "error_max_budget_usd"
            if record.get("is_error") and not end["budget_hit"]:
                end["error"] = f"{subtype} (API status {record.get('api_error_status')})"
    if not end["models_used"] and end["model"]:
        end["models_used"] = [end["model"]]
    return end


def run_session(req: SessionRequest) -> SessionResult:
    """Run one session, saving its record as it goes. Kill its whole process group on timeout.

    If the runner itself is interrupted, the session's group is stopped and the
    interrupt goes on up. A `claude_bin` that cannot be started raises OSError.
    """
    started = time.monotonic()
    timed_out = False
    with open(req.log_path, "wb") as out, open(req.log_path.with_suffix(".stderr"), "wb") as err:
        proc = subprocess.Popen(
            build_command(req), cwd=req.cwd, env=req.env, stdin=subprocess.DEVNULL,
            stdout=out, stderr=err,
            start_new_session=True,  # its own process group, so every child can be stopped
        )
        try:
            proc.wait(timeout=max(req.timeout_seconds, 0.1))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:  # the clock ran out, or the runner itself was interrupted
            if proc.poll() is None:
                stop_group(proc)
    seconds = round(time.monotonic() - started, 1)
    end = session_ending(read_jsonl(req.log_path))
    code = proc.returncode
    state: State
    if timed_out:
        state, detail = "timed_out", f"stopped after {req.timeout_seconds:.0f} s"
    elif not end["started"]:
        state, detail = "didnt_start", f"no init record (exit code {code})"
    elif end["budget_hit"]:
        state, detail = "budget_hit", end["ended"]
    elif end["error"]:
        state, detail = "error", end["error"]
    elif end["ended"] is None:
        state, detail = "error", f"ended without a result record (exit code {code})"
    else:
        state, detail = "finished", end["ended"]
    return SessionResult(state=state, session_id=end["session_id"], cost_usd=end["cost_usd"],
                         models_used=end["models_used"], exit_code=code, seconds=seconds,
                         detail=detail)
