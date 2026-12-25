"""One lock per goal, so two unattended runs never work the same goal at once.

    with hold_lock(folder, started_at=...) as mine:
        ...  # the run

The lock is a file named `runner.lock` in the folder given. The loop (`goals.run_loop`)
keeps it in the goal's own folder (`.agent-workflow/goals/<goal id>/runs/`), so the
lock is per goal, not per run. It holds the owner's pid, host name and start time as JSON.

- Taking it is one exclusive create (O_CREAT | O_EXCL), never a check and then a
  write, so of two runs starting together only one gets it.
- A lock whose owner is alive is refused, naming the owner. An owner counts as
  alive when signal 0 reaches its pid on this host, when the probe is not allowed
  (another user's process), when it is on another host (this one cannot tell), and
  on any system without that probe (on Windows `os.kill` would end the process).
- A lock whose owner is dead is taken over. Taking over is guarded by a second
  file, `runner.lock.takeover`, made the same exclusive way. Holding it, the
  taker reads the lock again and removes it only if it still holds the dead
  owner's record; so a run that read the dead record late cannot remove the lock
  another run has just taken. A guard left behind by a process that died
  mid-takeover is never broken automatically: the person is asked to remove it.
- An empty or garbled lock, a symlink, or anything that cannot be read is refused
  with a request to remove it by hand. It may be a run that is starting right now
  and has not written yet.
- Every failure to take the lock is a LockError, including the file system's own
  (a folder this user may not write to), whose text it keeps.
- Giving it back removes the file only while it still holds our own record.

Standard library only, and no import from the rest of `goals`, like the session
starter and the ledger beside it. Nothing here reads a clock: the start time is
passed in.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path

#: Where in a goal's folder of records an unattended run keeps its lock and its runs.
RUNS_FOLDER = "runs"
LOCK_NAME = "runner.lock"
TAKEOVER_NAME = "runner.lock.takeover"
#: Bound on retries when the lock changes hands while this process looks at it.
_TRIES = 3
#: More than any real lock record needs; a bigger file is not one.
_MAX_BYTES = 4096
#: The largest process id the liveness probe can take (a signed 32-bit number).
_MAX_PID = 2**31 - 1


class LockError(RuntimeError):
    """The lock was not taken. The message says who holds it, or what to remove by hand."""


@dataclass(frozen=True)
class LockOwner:
    pid: int
    host: str
    started_at: str


def acquire_lock(folder: Path, *, started_at: str) -> LockOwner:
    """Take the goal's lock for this process, or raise LockError. Makes `folder` if needed."""
    path = folder / LOCK_NAME
    me = LockOwner(pid=os.getpid(), host=socket.gethostname(), started_at=started_at)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for _ in range(_TRIES):
            if _create(path, me):
                return me
            held = read_lock(folder)
            if held is None:
                continue  # given back between our create and our read: try again
            if _alive(held):
                raise LockError(_busy(held, path))
            if _take_over(folder, held, me):
                return me
    except OSError as exc:
        raise LockError(f"cannot take the lock in {folder}: {exc}. Check that the folder "
                        "exists and that this user may write to it.") from exc
    raise LockError(f"the lock {path} kept changing hands while this run tried to take it; "
                    "try again")


def release_lock(folder: Path, mine: LockOwner) -> bool:
    """Give the lock back. Removes it only while it holds `mine`; True when it did."""
    try:
        held = read_lock(folder)
    except LockError:
        return False  # garbled: not ours to remove
    if held != mine:
        return False
    (folder / LOCK_NAME).unlink(missing_ok=True)
    return True


def held_by_a_live_run(folder: Path) -> bool:
    """True only when a process on this machine that is still running holds the lock.

    For a rule that a run relaxes: a lock that cannot be read, or one from another host,
    which this one cannot check, counts as not held.
    """
    try:
        owner = read_lock(folder)
    except LockError:
        return False
    return owner is not None and owner.host == socket.gethostname() and _alive(owner)


@contextmanager
def hold_lock(folder: Path, *, started_at: str) -> Iterator[LockOwner]:
    """Hold the goal's lock for the length of a `with` block, and give it back after.

    When the block raises and giving the lock back fails too, the block's own error
    is the one raised; the failure to give it back is added to it as a note.
    """
    mine = acquire_lock(folder, started_at=started_at)
    try:
        yield mine
    except BaseException as error:
        try:
            release_lock(folder, mine)
        except Exception as release_error:  # noqa: BLE001 - keep the block's own error
            error.add_note(f"giving the lock back also failed: {release_error}")
        raise
    release_lock(folder, mine)


def read_lock(folder: Path) -> LockOwner | None:
    """Who holds the lock in `folder`, or None when no one does.

    Raises LockError for a lock that cannot be read or is not a lock record: empty,
    not JSON, keys missing or unknown, a pid that is not a whole number from 1 to
    2**31 - 1, an empty host, a symlink (never followed), or anything else that
    cannot be read, such as a folder of that name.
    """
    path = folder / LOCK_NAME
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LockError(_garbled(path, f"it cannot be read ({exc.strerror or exc})")) from exc
    try:
        raw = b""
        while len(raw) <= _MAX_BYTES:
            chunk = os.read(fd, _MAX_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError as exc:
        raise LockError(_garbled(path, f"it cannot be read ({exc.strerror or exc})")) from exc
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = None
    owner = _owner(data) if len(raw) <= _MAX_BYTES else None
    if owner is None:
        raise LockError(_garbled(path, "it is empty or not a lock record"))
    return owner


def _owner(data: object) -> LockOwner | None:
    if not isinstance(data, dict) or set(data) != {f.name for f in fields(LockOwner)}:
        return None
    pid, host, started_at = data["pid"], data["host"], data["started_at"]
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= _MAX_PID:
        return None
    if not isinstance(host, str) or not host or not isinstance(started_at, str):
        return None
    return LockOwner(pid=pid, host=host, started_at=started_at)


def _create(path: Path, owner: LockOwner) -> bool:
    """Make `path` holding `owner`'s record, only if nothing is there. False when something is."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        data = memoryview(json.dumps(asdict(owner), sort_keys=True).encode("utf-8"))
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)  # ours, just made: an empty one would block every run
        raise
    os.close(fd)
    return True


def _alive(owner: LockOwner) -> bool:
    """Whether the owner may still be running. Anything this cannot tell counts as alive."""
    if owner.host != socket.gethostname():
        return True
    if os.name != "posix":
        return True
    try:
        os.kill(owner.pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # PermissionError: alive, owned by another user
    return True


def _take_over(folder: Path, dead: LockOwner, me: LockOwner) -> bool:
    """Replace the lock holding `dead`'s record with `me`'s. False when it no longer holds it."""
    guard = folder / TAKEOVER_NAME
    if not _create(guard, me):
        raise LockError(
            f"another process is taking over the lock in {folder} right now, or one stopped "
            f"while doing so. If no run is going, remove {guard} by hand and try again."
        )
    try:
        if read_lock(folder) != dead:
            return False  # taken over, or given back, since we read it
        (folder / LOCK_NAME).unlink()
        return _create(folder / LOCK_NAME, me)  # False if a plain start got in first
    finally:
        guard.unlink(missing_ok=True)


def _busy(owner: LockOwner, path: Path) -> str:
    where = (f"on host {owner.host}, which this machine cannot check"
             if owner.host != socket.gethostname() else f"on {owner.host}")
    return (f"another run holds the lock for this goal: pid {owner.pid} {where}, started "
            f"{owner.started_at} ({path}). Stop that run first; if it is gone, remove the file "
            "by hand.")


def _garbled(path: Path, why: str) -> str:
    return (f"the lock {path} is not usable: {why}. A run may be starting right now; if none "
            "is, remove it by hand.")
