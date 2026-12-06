"""Tests for the unattended run's lock: goals.runner.lock.

Lock files under tmp_path only. A few tests start small Python processes that take
the lock, so a real second process is seen; none starts an agent or a model.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from goals.runner import lock
from goals.runner.lock import (
    LOCK_NAME,
    TAKEOVER_NAME,
    LockError,
    LockOwner,
    acquire_lock,
    hold_lock,
    read_lock,
    release_lock,
)

HOST = socket.gethostname()
#: The folder holding the `goals` package this test imported, for the child processes.
SRC = Path(lock.__file__).resolve().parents[2]
CHILD = """
import sys
from pathlib import Path
from goals.runner.lock import LockError, acquire_lock
if sys.argv[3] == "wait":
    sys.stdin.readline()
try:
    mine = acquire_lock(Path(sys.argv[1]), started_at=sys.argv[2])
except LockError as exc:
    print("refused", exc, flush=True)
else:
    print("held", mine.pid, flush=True)
sys.stdin.readline()  # keep the lock until the test says go; then exit without releasing
"""


def dead_pid() -> int:
    """The pid of a process that has ended and been reaped."""
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


def write_record(folder: Path, **changes) -> dict:
    record = {"pid": dead_pid(), "host": HOST, "started_at": "2026-12-07T09:00:00Z"}
    record.update(changes)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / LOCK_NAME).write_text(json.dumps(record))
    return record


def on_disk(folder: Path) -> dict:
    return json.loads((folder / LOCK_NAME).read_text())


def child(folder: Path, started_at: str, *, wait: bool = False) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, str(folder), started_at, "wait" if wait else "now"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)


def tell(process: subprocess.Popen) -> None:
    process.stdin.write("go\n")
    process.stdin.flush()


def end(process: subprocess.Popen) -> None:
    try:
        tell(process)
        process.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()
        process.wait()


# --- Taking and giving back ----------------------------------------------------------------


def test_taking_the_lock_writes_pid_host_and_start_time(tmp_path: Path) -> None:
    folder = tmp_path / "runs"  # made on first use
    mine = acquire_lock(folder, started_at="2026-12-07T10:00:00Z")
    assert mine == LockOwner(pid=os.getpid(), host=HOST, started_at="2026-12-07T10:00:00Z")
    assert on_disk(folder) == {"pid": os.getpid(), "host": HOST,
                               "started_at": "2026-12-07T10:00:00Z"}
    assert read_lock(folder) == mine
    assert stat.S_IMODE((folder / LOCK_NAME).stat().st_mode) == 0o600


def test_no_lock_reads_as_none(tmp_path: Path) -> None:
    assert read_lock(tmp_path) is None


def test_a_held_lock_is_refused_naming_its_pid_and_start_time(tmp_path: Path) -> None:
    acquire_lock(tmp_path, started_at="10:00")
    with pytest.raises(LockError, match=rf"pid {os.getpid()}\b.*started 10:00"):
        acquire_lock(tmp_path, started_at="10:05")
    assert on_disk(tmp_path)["started_at"] == "10:00"


def test_release_removes_only_our_own_lock(tmp_path: Path) -> None:
    mine = acquire_lock(tmp_path, started_at="10:00")
    someone_else = LockOwner(pid=mine.pid, host=mine.host, started_at="09:00")
    assert release_lock(tmp_path, someone_else) is False
    assert (tmp_path / LOCK_NAME).exists()
    assert release_lock(tmp_path, mine) is True
    assert not (tmp_path / LOCK_NAME).exists()
    assert release_lock(tmp_path, mine) is False  # nothing left to release


def test_release_leaves_a_garbled_lock_alone(tmp_path: Path) -> None:
    (tmp_path / LOCK_NAME).write_text("not a lock")
    assert release_lock(tmp_path, LockOwner(os.getpid(), HOST, "10:00")) is False
    assert (tmp_path / LOCK_NAME).read_text() == "not a lock"


def test_hold_lock_gives_it_back_on_the_way_out_even_after_an_error(tmp_path: Path) -> None:
    with hold_lock(tmp_path, started_at="10:00") as mine:
        assert read_lock(tmp_path) == mine
    assert read_lock(tmp_path) is None
    with pytest.raises(RuntimeError, match="boom"):
        with hold_lock(tmp_path, started_at="10:01"):
            raise RuntimeError("boom")
    assert read_lock(tmp_path) is None


# --- Who counts as alive ---------------------------------------------------------------------


def test_a_dead_owner_on_this_host_is_taken_over(tmp_path: Path) -> None:
    write_record(tmp_path)
    mine = acquire_lock(tmp_path, started_at="10:00")
    assert on_disk(tmp_path) == {"pid": os.getpid(), "host": HOST, "started_at": "10:00"}
    assert mine.pid == os.getpid()
    assert not (tmp_path / TAKEOVER_NAME).exists()


def test_a_pid_we_may_not_signal_counts_as_alive(tmp_path: Path, monkeypatch) -> None:
    record = write_record(tmp_path, pid=4242)

    def kill(pid: int, sig: int) -> None:
        raise PermissionError("owned by another user")

    monkeypatch.setattr(os, "kill", kill)
    with pytest.raises(LockError, match="pid 4242"):
        acquire_lock(tmp_path, started_at="10:00")
    assert on_disk(tmp_path) == record


def test_an_owner_on_another_host_counts_as_alive(tmp_path: Path) -> None:
    record = write_record(tmp_path, host=HOST + "-elsewhere")
    with pytest.raises(LockError, match="cannot check"):
        acquire_lock(tmp_path, started_at="10:00")
    assert on_disk(tmp_path) == record


def test_off_posix_no_pid_is_probed_and_every_owner_counts_as_alive(monkeypatch) -> None:
    # On Windows os.kill(pid, 0) would end the process instead of probing it.
    gone = LockOwner(pid=dead_pid(), host=HOST, started_at="x")
    assert lock._alive(gone) is False

    def kill(pid: int, sig: int) -> None:
        raise AssertionError("os.kill must not be called here")

    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(lock.os, "name", "nt")
    assert lock._alive(gone) is True


GARBLED = [
    ("empty", ""),
    ("not JSON", "pid 12"),
    ("a JSON list", "[1, 2]"),
    ("a key missing", json.dumps({"pid": 12, "host": HOST})),
    ("an unknown key", json.dumps({"pid": 12, "host": HOST, "started_at": "x", "run": 1})),
    ("pid a string", json.dumps({"pid": "12", "host": HOST, "started_at": "x"})),
    ("pid a bool", json.dumps({"pid": True, "host": HOST, "started_at": "x"})),
    ("pid zero", json.dumps({"pid": 0, "host": HOST, "started_at": "x"})),
    ("pid negative", json.dumps({"pid": -5, "host": HOST, "started_at": "x"})),
    ("pid too big for a process id", json.dumps({"pid": 2**31, "host": HOST, "started_at": "x"})),
    ("host empty", json.dumps({"pid": 12, "host": "", "started_at": "x"})),
    ("start time a number", json.dumps({"pid": 12, "host": HOST, "started_at": 3})),
]


@pytest.mark.parametrize("text", [row[1] for row in GARBLED], ids=[row[0] for row in GARBLED])
def test_a_garbled_lock_is_refused_and_left_for_a_person(tmp_path: Path, text: str) -> None:
    (tmp_path / LOCK_NAME).write_text(text)
    with pytest.raises(LockError, match="remove it by hand"):
        acquire_lock(tmp_path, started_at="10:00")
    assert (tmp_path / LOCK_NAME).read_text() == text


def test_a_symlink_at_the_lock_path_is_not_followed(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"pid": dead_pid(), "host": HOST, "started_at": "x"}))
    (tmp_path / LOCK_NAME).symlink_to(target)
    with pytest.raises(LockError, match="remove it by hand"):
        acquire_lock(tmp_path, started_at="10:00")
    assert (tmp_path / LOCK_NAME).is_symlink()


# --- Two takeovers of one dead lock ----------------------------------------------------------


def test_two_takeovers_one_after_the_other_only_the_first_wins(tmp_path: Path) -> None:
    write_record(tmp_path)
    acquire_lock(tmp_path, started_at="A")
    with pytest.raises(LockError, match="started A"):
        acquire_lock(tmp_path, started_at="B")
    assert on_disk(tmp_path)["started_at"] == "A"


def test_a_takeover_that_read_the_dead_lock_cannot_remove_the_winners(tmp_path: Path,
                                                                     monkeypatch) -> None:
    # B reads the dead record. Before B removes it, A takes the lock over. B must not
    # then remove A's fresh lock and make its own: both would think they hold it.
    write_record(tmp_path)
    real_alive = lock._alive
    raced: list[bool] = []

    def a_wins_first(owner: LockOwner) -> bool:
        if not raced:  # B's first look; A is not watched
            raced.append(True)
            acquire_lock(tmp_path, started_at="A")
        return real_alive(owner)

    monkeypatch.setattr(lock, "_alive", a_wins_first)
    with pytest.raises(LockError, match="started A"):
        acquire_lock(tmp_path, started_at="B")
    assert on_disk(tmp_path)["started_at"] == "A"
    assert not (tmp_path / TAKEOVER_NAME).exists()


def test_a_takeover_in_progress_elsewhere_is_refused(tmp_path: Path) -> None:
    record = write_record(tmp_path)
    (tmp_path / TAKEOVER_NAME).write_text("{}")  # another process is mid-takeover, or died there
    with pytest.raises(LockError, match=TAKEOVER_NAME):
        acquire_lock(tmp_path, started_at="10:00")
    assert on_disk(tmp_path) == record
    assert (tmp_path / TAKEOVER_NAME).exists()  # never broken automatically


def test_a_failed_write_leaves_no_empty_lock_behind(tmp_path: Path, monkeypatch) -> None:
    def write(fd: int, data) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(os, "write", write)
    with pytest.raises(LockError, match="disk full"):
        acquire_lock(tmp_path, started_at="10:00")
    monkeypatch.undo()
    assert not (tmp_path / LOCK_NAME).exists()


def open_files() -> int:
    return len(os.listdir("/dev/fd"))


def test_a_folder_where_the_lock_should_be_cannot_be_read_and_leaks_nothing(
        tmp_path: Path) -> None:
    (tmp_path / LOCK_NAME).mkdir()
    before = open_files()
    with pytest.raises(LockError, match="cannot be read.*remove it by hand"):
        acquire_lock(tmp_path, started_at="10:00")
    with pytest.raises(LockError, match="cannot be read"):
        read_lock(tmp_path)
    assert release_lock(tmp_path, LockOwner(os.getpid(), HOST, "10:00")) is False
    assert open_files() == before
    assert (tmp_path / LOCK_NAME).is_dir()


@pytest.fixture
def read_only(tmp_path: Path):
    folder = tmp_path / "runs"
    folder.mkdir()
    yield folder
    folder.chmod(0o700)


def test_a_folder_the_lock_cannot_be_made_in_is_a_lock_error(read_only: Path) -> None:
    read_only.chmod(0o500)
    with pytest.raises(LockError, match="cannot take the lock.*Permission denied"):
        acquire_lock(read_only, started_at="10:00")


def test_a_guard_that_cannot_be_made_is_a_lock_error(read_only: Path) -> None:
    record = write_record(read_only)  # a dead owner, so a takeover is tried
    read_only.chmod(0o500)
    with pytest.raises(LockError, match="cannot take the lock.*Permission denied"):
        acquire_lock(read_only, started_at="10:00")
    assert on_disk(read_only) == record


def test_hold_lock_keeps_the_bodys_error_when_giving_back_also_fails(tmp_path: Path,
                                                                    monkeypatch) -> None:
    def release(folder: Path, mine: LockOwner) -> bool:
        raise OSError("cannot remove the lock")

    monkeypatch.setattr(lock, "release_lock", release)
    with pytest.raises(RuntimeError, match="boom") as raised:
        with hold_lock(tmp_path, started_at="10:00"):
            raise RuntimeError("boom")
    assert any("cannot remove the lock" in note for note in raised.value.__notes__)


# --- Real second processes -------------------------------------------------------------------


def test_a_lock_held_by_another_process_is_refused_until_that_process_dies(tmp_path: Path) -> None:
    holder = child(tmp_path, "child-start")
    try:
        assert holder.stdout.readline().split() == ["held", str(holder.pid)]
        with pytest.raises(LockError, match=rf"pid {holder.pid}\b.*started child-start"):
            acquire_lock(tmp_path, started_at="parent-start")
    finally:
        end(holder)  # it exits without releasing, as a crashed run would
    assert on_disk(tmp_path)["pid"] == holder.pid
    mine = acquire_lock(tmp_path, started_at="parent-start")
    assert on_disk(tmp_path) == {"pid": os.getpid(), "host": HOST, "started_at": "parent-start"}
    assert release_lock(tmp_path, mine) is True


def test_two_processes_racing_to_take_over_one_dead_lock_cannot_both_win(tmp_path: Path) -> None:
    write_record(tmp_path)
    racers = [child(tmp_path, f"racer-{n}", wait=True) for n in (1, 2)]
    try:
        for racer in racers:
            tell(racer)
        results = [racer.stdout.readline().split() for racer in racers]
        assert sorted(result[0] for result in results) == ["held", "refused"], results
        winner = next(r for r, result in zip(racers, results) if result[0] == "held")
        assert on_disk(tmp_path)["pid"] == winner.pid
    finally:
        for racer in racers:
            end(racer)
