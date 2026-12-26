"""Start one headless Claude Code session and report how it ended.

    result = run_session(SessionRequest(prompt=..., cwd=..., ...))

The session runs as `claude -p ... --output-format stream-json`, in its own
process group, with its record saved to `log_path` as it goes (stderr beside it,
with the suffix `.stderr`). When the clock runs out, the session and every
process it started are stopped: SIGTERM, then SIGKILL. So is whatever a session
that ended by itself left running in its group. An interrupt that arrives while a
session is being stopped waits until it is gone (see `stop_group`). When processes
could not be stopped, the result's `left_running` names their group.

Two things only an unattended run asks for (the bench asks for neither):

- `should_stop`, asked every `poll_seconds` while the session runs. Once it says
  yes, the session's group gets SIGINT first, then SIGTERM, then SIGKILL, and the
  session ends as `stopped`. The clock's path keeps its own two signals.
- `pid_path`, a small file naming the session: its pid, its process group, its start
  time as `ps` prints it, and the session id it was started with (`session_id`, or for
  a resumed session the id it resumes, `resume_id`). It is written
  (through a temp file and a rename) before the wait, and removed once the session has
  ended. While processes are still in the group, it is removed only as the result is
  returned: after an interrupt the step stays open, and the file names them. A runner that is killed hard leaves it behind,
  and `stop_leftover` stops that session from it later. With no start time to record, the
  session is stopped at once.

Standard library only, and no import from the rest of `goals`: the test bench
loads this file by its path, so that it always runs the copy in its own checkout.
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

#: How a session ended, checked in this order: the clock ran out; it was stopped on
#: request (`should_stop`); it never started (no `system/init` record); it hit its
#: budget; it ended with an error or without a result record; it finished.
State = Literal["finished", "budget_hit", "timed_out", "stopped", "error", "didnt_start"]

#: The signals that end a session whose clock ran out, and the gentler order a stop
#: request uses. Each is sent to the whole process group, with a short wait after it.
#: Names, looked up only when sent: Windows has no SIGKILL, and importing this module
#: there must still work.
CLOCK_SIGNALS = ("SIGTERM", "SIGKILL")
STOP_SIGNALS = ("SIGINT", "SIGTERM", "SIGKILL")

#: The token counters a result record carries: the top-level ones of `usage`, and the
#: same four for each model in `modelUsage`. Other fields repeat or describe them (the
#: nested `cache_creation` and `iterations`, the 5-minute and 1-hour cache splits,
#: `thinkingTokens`), or are not tokens (`contextWindow`, `maxOutputTokens`, request
#: counts), so they are not added.
USAGE_COUNTERS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                  "cache_read_input_tokens")
MODEL_USAGE_COUNTERS = ("inputTokens", "outputTokens", "cacheCreationInputTokens",
                        "cacheReadInputTokens")

#: The most characters `session_ending` puts in its error for each of a result record's
#: subtype, API status and own `result` text, the "..." that marks a cut included.
ERROR_TEXT_LIMIT = 200

#: The kinds of record that show a session began, so it may have cost something.
SESSION_RECORDS = ("system", "assistant", "user", "result")
#: `ps` runs with this environment, so it prints a start time the same way in every process.
_PS_ENV = {"PATH": "/bin:/usr/bin", "LC_ALL": "C", "TZ": "UTC"}
#: The largest process id there is (a signed 32-bit number).
_MAX_PID = 2**31 - 1


@dataclass
class SessionRequest:
    prompt: str
    cwd: Path
    model: str | None  # None: no --model flag, so the tool picks its own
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
    session_id: str | None = None  # --session-id: an id the caller chose (the tool wants a UUID)
    disallowed_tools: Sequence[str] = ()  # --disallowedTools; left out when empty
    should_stop: Callable[[], bool] | None = None  # asked while the session runs; see above
    poll_seconds: float | None = None  # how often; required, above zero, with should_stop
    pid_path: Path | None = None  # see above


@dataclass
class SessionResult:
    state: State
    session_id: str | None
    cost_usd: float | None
    models_used: list[str] = field(default_factory=list)
    exit_code: int | None = None
    seconds: float = 0.0
    detail: str | None = None
    ending: dict = field(default_factory=dict)  # everything `session_ending` read from the record
    left_running: int | None = None  # a process group that still had processes after the stop


def build_command(req: SessionRequest) -> list[str]:
    """The argument list for one headless session. Run without a shell, so no alias applies.

    A flag for a field left at its default is left out, so a request made the way the
    bench makes one gives the same list it always did.
    """
    cmd = [str(req.claude_bin), "-p", req.prompt]
    if req.model is not None:
        cmd += ["--model", req.model]
    cmd += [
        "--setting-sources", "project,local",
        "--plugin-dir", str(req.plugin_dir),
        "--add-dir", str(req.add_dir),
        "--permission-mode", "acceptEdits",
        "--permission-prompts", "none",
        "--max-budget-usd", f"{req.budget_usd:.2f}",
    ]
    if req.session_id:
        cmd += ["--session-id", req.session_id]
    if req.resume_id:
        cmd += ["--resume", req.resume_id]
    if req.note:
        cmd += ["--append-system-prompt", req.note]
    cmd += ["--allowedTools", *req.allowed_tools]
    if req.disallowed_tools:
        cmd += ["--disallowedTools", *req.disallowed_tools]
    cmd += ["--output-format", "stream-json", "--verbose", "--include-hook-events"]
    return cmd


def stop_group(proc: subprocess.Popen | _Leftovers, signals: Sequence[str] = CLOCK_SIGNALS) -> None:
    """Stop a session and every process it started: they all share its process group.

    Each signal in turn, with up to 3 seconds' wait after it. An interrupt that arrives
    meanwhile (Ctrl-C, or a signal the runner turns into one) does not cut the stopping
    short, which would leave the session running: it is kept, the wait goes on to the same
    deadline, and the interrupt is raised again once the session has ended.
    """
    interrupts: list[KeyboardInterrupt] = []
    for name in signals:
        try:
            os.killpg(proc.pid, getattr(signal, name))
        except (ProcessLookupError, PermissionError):  # nothing left that can be signalled
            break
        except KeyboardInterrupt as exc:  # it came after the signal was sent
            interrupts.append(exc)
        _wait_through_interrupts(proc, 3, interrupts)
    _wait_through_interrupts(proc, None, interrupts)
    if interrupts:
        raise interrupts[0]


class _Leftovers:
    """What a session that ended by itself left in its process group, as `stop_group` takes
    it: `wait` returns once the group is gone."""

    def __init__(self, pgid: int) -> None:
        self.pid = pgid

    def wait(self, timeout: float | None = None) -> None:
        # With no timeout it still gives up after 3 s: a process this user may not signal
        # must not hold the runner for as long as it lives.
        deadline = time.monotonic() + (3 if timeout is None else timeout)
        while not _group_gone(self.pid):
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("process group", timeout)
            time.sleep(0.05)


def _wait_through_interrupts(proc: subprocess.Popen | _Leftovers, seconds: float | None,
                             interrupts: list[KeyboardInterrupt]) -> None:
    """Wait for the process up to `seconds` from now (None: until it ends), as one plain
    `wait` when nothing interrupts it. An interrupt is added to `interrupts` and the wait
    goes on to the same deadline."""
    deadline = None if seconds is None else time.monotonic() + seconds
    timeout = seconds
    while True:
        try:
            if timeout is None:
                proc.wait()
            else:
                proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            return
        except KeyboardInterrupt as exc:
            interrupts.append(exc)
            if deadline is not None:
                timeout = max(deadline - time.monotonic(), 0)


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
    that is an error other than the budget, and never cleared: its subtype and API
    status, then ": " and the first line of the record's own `result` text when it has
    any, so "Not logged in" shows. Each is plain one-line text of at most
    `ERROR_TEXT_LIMIT` characters, with no backticks).

    And what an unattended run checks:

    - usage_tokens: the `USAGE_COUNTERS` of the last result record's `usage`, summed;
      model_usage_tokens: the `MODEL_USAGE_COUNTERS` of each model in its `modelUsage`,
      summed. None when the record holds none of them.
    - plugins: one entry per `system/init` record, in order: the plugins it lists, as
      {"name", "path"}, or None when it lists none.
    - hooks: hook event name -> the outcome of each hook run for it, from the
      `system/hook_response` records (`--include-hook-events`).
    - result_last: whether the stream's last record is a result record. Only then do
      its cost and tokens cover the whole session: a later turn (a background task
      reporting back starts one) adds to them.
    - session_records: how many records show a session began: `system` (hooks and the
      start record), `assistant`, `user` and `result` records.
    """
    end = {"started": False, "session_id": None, "model": None, "claude_code_version": None,
           "ended": None, "error": None, "budget_hit": False, "cost_usd": None,
           "models_used": [], "usage_tokens": None, "model_usage_tokens": None,
           "plugins": [], "hooks": {}, "result_last": False, "session_records": 0}
    for record in records:
        kind, subtype = record.get("type"), record.get("subtype")
        if kind in SESSION_RECORDS:
            end["session_records"] += 1
        if kind == "system" and subtype == "init":
            end.update(started=True, session_id=record.get("session_id"),
                       model=record.get("model"),
                       claude_code_version=record.get("claude_code_version"))
            end["plugins"].append(_plugins(record.get("plugins")))
        elif kind == "system" and subtype == "hook_response":
            event = record.get("hook_event")
            if isinstance(event, str):
                end["hooks"].setdefault(event, []).append(record.get("outcome"))
        elif kind == "result":
            end["ended"] = subtype
            end["cost_usd"] = record.get("total_cost_usd")
            end["models_used"] = sorted(record.get("modelUsage") or {})
            end["budget_hit"] = subtype == "error_max_budget_usd"
            if record.get("is_error") and not end["budget_hit"]:
                error = (f"{_plain(subtype)} "
                         f"(API status {_plain(record.get('api_error_status'))})")
                text = _error_text(record.get("result"))
                end["error"] = f"{error}: {text}" if text else error
            end["usage_tokens"] = _tokens([record.get("usage")], USAGE_COUNTERS)
            per_model = record.get("modelUsage")
            end["model_usage_tokens"] = _tokens(
                per_model.values() if isinstance(per_model, dict) else (), MODEL_USAGE_COUNTERS)
    if not end["models_used"] and end["model"]:
        end["models_used"] = [end["model"]]
    end["result_last"] = bool(records) and records[-1].get("type") == "result"
    return end


def _error_text(text: object) -> str:
    """The first line of an error record's `result` text that has anything in it, as plain
    one-line text (`_plain`). "" when it is not text or has none.

    The error goes into one-line reasons (the run's report, its notify message, the bench's
    list), so the text is made one line here, whatever line break it used."""
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        if flat := _flat(line):
            return _cut(flat)
    return ""


def _plain(value: object) -> str:
    """`value` as plain one-line text of at most `ERROR_TEXT_LIMIT` characters."""
    return _cut(_flat(str(value)))


def _flat(text: str) -> str:
    """`text` as one line of plain text: no backticks, no characters that cannot be printed,
    blank space collapsed. The same rule as `goals.run_state.one_line`, copied because this
    file imports nothing from Goals; backticks make text pose as a command."""
    return " ".join("".join(ch for ch in text.replace("`", "")
                            if ch.isspace() or ch.isprintable()).split())


def _cut(flat: str) -> str:
    """`flat` cut to `ERROR_TEXT_LIMIT` characters, ending in "..." when it was cut."""
    if len(flat) <= ERROR_TEXT_LIMIT:
        return flat
    return flat[:ERROR_TEXT_LIMIT - 3].rstrip() + "..."


def _plugins(listed: object) -> list[dict] | None:
    if not isinstance(listed, list):
        return None
    return [{"name": entry.get("name"), "path": entry.get("path")}
            for entry in listed if isinstance(entry, dict)]


def _tokens(parts: Iterable[object], counters: Sequence[str]) -> int | None:
    """The named counters summed over the parts that are JSON objects; None when none is there."""
    total, found = 0, False
    for part in parts:
        if not isinstance(part, dict):
            continue
        for name in counters:
            value = part.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                total, found = total + value, True
    return total if found else None


def tokens_so_far(log_path: Path) -> int:
    """The tokens a session's record shows it has used, read while the session runs.

    One API response shows as one or more `assistant` records with the same message id
    and `usage`: it counts once, over the `USAGE_COUNTERS`. Helper agents' responses
    count too, as in `modelUsage` at the end. The output count is written before a
    response is whole, so this runs a little under the final figure. What cannot be used
    (no file, not JSON, no message id, no counters) counts as 0.
    """
    try:
        records = read_jsonl(log_path)
    except (OSError, RecursionError):
        return 0
    responses: dict[str, int] = {}
    for record in records:
        message = record.get("message")
        if record.get("type") != "assistant" or not isinstance(message, dict):
            continue
        response, used = message.get("id"), _tokens([message.get("usage")], USAGE_COUNTERS)
        if isinstance(response, str) and used is not None:
            responses[response] = max(responses.get(response, 0), used)
    return sum(responses.values())


def run_session(req: SessionRequest) -> SessionResult:
    """Run one session, saving its record as it goes. Kill its whole process group on timeout.

    If the runner itself is interrupted, the session's group is stopped and the
    interrupt goes on up. A `claude_bin` that cannot be started raises OSError, as
    does a pid file that cannot be written (the session is stopped first). A
    `should_stop` without a `poll_seconds` above zero raises ValueError before
    anything starts.
    """
    if req.should_stop is not None and not _above_zero(req.poll_seconds):
        raise ValueError(f"poll_seconds must be a number above zero when should_stop is given; "
                         f"got {req.poll_seconds!r}")
    started = time.monotonic()
    timed_out = stopped = False
    left_running = None
    with open(req.log_path, "wb") as out, open(req.log_path.with_suffix(".stderr"), "wb") as err:
        proc = subprocess.Popen(
            build_command(req), cwd=req.cwd, env=req.env, stdin=subprocess.DEVNULL,
            stdout=out, stderr=err,
            start_new_session=True,  # its own process group, so every child can be stopped
        )
        try:
            if req.pid_path is not None:  # a resumed session goes on under the id it had
                write_pid_file(req.pid_path, proc.pid, req.session_id or req.resume_id)
            if req.should_stop is None:
                proc.wait(timeout=max(req.timeout_seconds, 0.1))
            else:
                stopped = _wait_unless_stopped(proc, req, started + max(req.timeout_seconds, 0.1))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:  # the clock ran out, a stop was asked for, the runner itself was interrupted,
            # or the session ended by itself, perhaps leaving processes in its group
            interrupted = None
            running = proc.poll() is None
            # While any member lives the OS keeps the group id reserved, so members found
            # right after the session ended are its own leftovers. POSIX only (`os.killpg`).
            left = (None if running or os.name != "posix" or _group_gone(proc.pid)
                    else _Leftovers(proc.pid))
            if running or left:
                try:
                    stop_group(proc if running else left,
                               STOP_SIGNALS if running and stopped else CLOCK_SIGNALS)
                except KeyboardInterrupt as exc:  # raised only once the session has ended
                    interrupted = exc
            left_running = proc.pid if _outlives_the_stop(proc.pid) else None
            # Not reached if stopping it failed: it may still run. Kept here while processes
            # are left, so that an interrupt before the return leaves the next start the file.
            if req.pid_path is not None and not left_running:
                req.pid_path.unlink(missing_ok=True)
            if interrupted is not None:
                raise interrupted
    seconds = round(time.monotonic() - started, 1)
    end = session_ending(read_jsonl(req.log_path))
    code = proc.returncode
    state: State
    if timed_out:
        state, detail = "timed_out", f"stopped after {req.timeout_seconds:.0f} s"
    elif stopped:
        state, detail = "stopped", f"stopped on request after {seconds:.0f} s"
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
    if req.pid_path is not None and left_running:  # the result names the group instead
        req.pid_path.unlink(missing_ok=True)
    return SessionResult(state=state, session_id=end["session_id"], cost_usd=end["cost_usd"],
                         models_used=end["models_used"], exit_code=code, seconds=seconds,
                         detail=detail, ending=end, left_running=left_running)


def _outlives_the_stop(pgid: int) -> bool:
    """Whether the group still has processes, after up to 1 s for those just sent SIGKILL
    to go. POSIX only: elsewhere there is no group to look at."""
    if os.name != "posix":
        return False
    try:
        _Leftovers(pgid).wait(1)
    except subprocess.TimeoutExpired:
        return True
    return False


def _above_zero(value: object) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and value > 0)


def _wait_unless_stopped(proc: subprocess.Popen, req: SessionRequest, deadline: float) -> bool:
    """Wait for the session, asking `should_stop` every `poll_seconds`. True once it says yes,
    False when the session ended first. Raises TimeoutExpired when the clock runs out first."""
    while True:
        try:
            proc.wait(timeout=max(min(req.poll_seconds, deadline - time.monotonic()), 0))
            return False
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise
            if req.should_stop():
                return True


# ---------------------------------------------------------------- the pid file


def write_pid_file(path: Path, pid: int, session_id: str | None) -> None:
    """Name a running session in `path`: its pid, its process group, its start time and
    the session id it was started with.

    The session was started with `start_new_session`, so it leads a process group of
    its own whose id is its pid. The text goes to a temp file beside `path` (private to
    its owner), then a rename puts it in place, so a reader never sees half of one.
    OSError, with nothing written, when `ps` cannot give the start time.
    """
    started = process_start(pid)
    if started is None:  # a record with no start time could never be trusted later
        raise OSError(f"the start time of pid {pid} cannot be read with ps, so no pid file "
                      "that could later tell this session apart was written")
    text = json.dumps({"pid": pid, "pgid": pid, "started": started,
                       "session_id": session_id}, sort_keys=True) + "\n"
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def process_start(pid: int) -> str | None:
    """When the process with this pid started, as `ps` prints it; None when that cannot be read.

    Two processes that had the same pid one after the other have different start times,
    so this tells a session apart from a later process that was given its pid.
    """
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                              text=True, env=_PS_ENV, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.strip()
    return text if done.returncode == 0 and text else None


def stop_leftover(pid_path: Path, session_id: str) -> str | None:
    """Stop the session a pid file names, if that session is still running.

    For a runner that was killed hard: its session runs on in its own process group.
    None when there is no pid file. Otherwise a sentence saying what was found and
    done, and the file is removed.

    The file is refused, nothing is signalled and it is kept for the person to look at
    (ValueError), unless it is a pid record whose pid and group are the same number
    above 1 (a session leads a group of its own), whose group is not this process's
    own, which holds the start time `ps` gave when it was written, and whose session id
    is `session_id`, the one the caller expects there. Then:

    - The pid exists, running or ended but not yet reaped (a zombie), in that same
      group, and `ps` gives it the recorded start time: it is the session, and its
      whole group gets SIGTERM, then SIGKILL. In another group, or with another start
      time, it is a later process given the same pid, and it is left alone.
    - The pid is gone and so is its group: the session had ended.
    - The pid is gone but its group still has processes: nothing ties them to the
      session any more (the pid file sits where a session could have edited it), so
      nothing is signalled. RuntimeError, and the file is kept: a person must look
      at that group, stop what belongs to the session, then remove the file.

    RuntimeError too when the session may still run but cannot be checked or stopped.
    """
    try:
        text = pid_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    pid, pgid, started = _pid_record(text, pid_path, session_id)
    try:
        group = os.getpgid(pid)
    except ProcessLookupError:
        group = None
    except PermissionError as exc:
        raise RuntimeError(f"pid {pid} from {pid_path} cannot be looked at, so this run cannot "
                           "tell whether it is the session left running; check it by hand, "
                           "then remove the file") from exc
    zombie = _zombie(pid)
    if group is None and zombie:
        group = _ps_group(pid)  # macOS gives no group for a zombie, but ps does
    if group is not None:
        if group != pgid:
            said = (f"pid {pid} is now another process (in group {group}, not {pgid}); it was "
                    "left alone")
        else:
            now = process_start(pid)
            if now is None:
                raise RuntimeError(f"pid {pid} from {pid_path} leads group {pgid} as the session "
                                   "did, but its start time cannot be read to tell whether it is "
                                   "the session left running; stop it by hand if it is, then "
                                   "remove the file")
            if now != started:
                said = (f"pid {pid} is now another process (it started {now}, the session "
                        f"{started}); it was left alone")
            else:
                _stop_group_id(pgid)
                said = (f"stopped the session left running (pid {pid}, process group {pgid})"
                        if not zombie else
                        f"the session's own process (pid {pid}) had ended but was not reaped; "
                        f"its process group {pgid} was stopped")
    elif _group_gone(pgid):
        said = f"the session it names (pid {pid}) had already ended"
    else:
        raise RuntimeError(
            f"the session's own process (pid {pid}) has ended, but its process group {pgid} "
            "still has processes. Nothing ties them to the session any more, so none was "
            f"signalled: look at process group {pgid} by hand, stop what belongs to the "
            f"session, then remove {pid_path}")
    pid_path.unlink(missing_ok=True)
    return said


def _pid_record(text: str, path: Path, session_id: str) -> tuple[int, int, str]:
    """The pid, group and start time of a pid file, or ValueError saying why it is refused."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not (isinstance(data, dict) and set(data) == {"pid", "pgid", "started", "session_id"}
            and all(not isinstance(n, bool) and isinstance(n, int) and 0 < n <= _MAX_PID
                    for n in (data["pid"], data["pgid"]))
            and (data["started"] is None or isinstance(data["started"], str))
            and (data["session_id"] is None or isinstance(data["session_id"], str))):
        raise ValueError(f"{path} is not a session pid record; nothing was signalled. Check by "
                         "hand whether a session from the step it belongs to still runs, then "
                         "remove it")
    pid, pgid, started = data["pid"], data["pgid"], data["started"]
    why = None
    if pid != pgid:
        why = f"it names pid {pid} in group {pgid}, but a session leads a group of its own"
    elif pid <= 1:
        why = f"it names pid {pid}, which is never a session"
    elif pgid == os.getpgrp():
        why = f"it names group {pgid}, this runner's own"
    elif not started:
        why = ("it records no start time, so the session cannot be told apart from a later "
               "process given its pid")
    elif not session_id or data["session_id"] != session_id:
        why = (f"it names session {data['session_id']!r}, not {session_id!r}, the one expected "
               "there")
    if why:
        raise ValueError(f"{path} is refused and nothing was signalled: {why}. Check by hand "
                         f"whether pid {pid} is a session left running, then remove the file")
    return pid, pgid, started


def _zombie(pid: int) -> bool:
    """Whether `ps` says the process has ended and waits to be reaped (state Z)."""
    try:
        done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                              text=True, env=_PS_ENV, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and done.stdout.strip().startswith("Z")


def _ps_group(pid: int) -> int | None:
    """The process group `ps` gives for a pid, or None."""
    try:
        done = subprocess.run(["ps", "-o", "pgid=", "-p", str(pid)], capture_output=True,
                              text=True, env=_PS_ENV, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.strip()
    return int(text) if done.returncode == 0 and text.isdigit() else None


def _live_members(pgid: int) -> bool:
    """Whether the group has a process that is not a zombie. True when `ps` cannot say, so a
    group that cannot be checked is never taken for gone."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pgid=", "-o", "stat="], capture_output=True,
                              text=True, env=_PS_ENV, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    if done.returncode != 0:
        return True
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == str(pgid) and not parts[1].startswith("Z"):
            return True
    return False


def _group_gone(pgid: int) -> bool:
    """No process of the group is left, or only zombies. macOS refuses even signal 0 to a
    group of zombies (PermissionError), so `ps` settles it then."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return not _live_members(pgid)


def _stop_group_id(pgid: int) -> None:
    """SIGTERM, then SIGKILL, to a process group this process did not start, waiting until
    it is gone (zombies count as gone). RuntimeError when it cannot be signalled or does
    not go."""
    for name in CLOCK_SIGNALS:
        try:
            os.killpg(pgid, getattr(signal, name))
        except ProcessLookupError:
            return
        except PermissionError as exc:
            if _group_gone(pgid):
                return
            raise RuntimeError(f"process group {pgid} may not be signalled by this user; "
                               "stop it by hand") from exc
        deadline = time.monotonic() + 3
        while True:
            if _group_gone(pgid):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    raise RuntimeError(f"process group {pgid} is still there after SIGKILL; stop it by hand")
