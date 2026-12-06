"""Tests for the unattended run's stop file: goals.runner.stop.

Plain files under tmp_path only: no process, no model.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from goals.runner.stop import STOP_NAME, clear_stop, request_stop, stop_requested

NOW = "2026-12-07T10:00:00+00:00"


def test_no_stop_file_means_no_stop(tmp_path: Path) -> None:
    assert stop_requested(tmp_path) is False
    assert stop_requested(tmp_path / "not made yet") is False


def test_a_stop_request_is_seen(tmp_path: Path) -> None:
    folder = tmp_path / "runs"  # made on the first request
    request_stop(folder, "going out", requested_at=NOW)
    assert stop_requested(folder) is True
    assert json.loads((folder / STOP_NAME).read_text()) == {
        "reason": "going out", "requested_at": NOW}


def test_clearing_takes_the_request_back(tmp_path: Path) -> None:
    request_stop(tmp_path, requested_at=NOW)
    assert clear_stop(tmp_path) is True
    assert stop_requested(tmp_path) is False
    assert clear_stop(tmp_path) is False  # nothing left to clear


def test_requesting_twice_is_fine_and_the_last_reason_stays(tmp_path: Path) -> None:
    request_stop(tmp_path, "first", requested_at=NOW)
    request_stop(tmp_path, "second", requested_at="2026-12-07T11:00:00+00:00")
    assert stop_requested(tmp_path) is True
    assert json.loads((tmp_path / STOP_NAME).read_text())["reason"] == "second"
    assert sorted(p.name for p in tmp_path.iterdir()) == [STOP_NAME]  # no temp file left


def test_a_request_without_a_time_records_one(tmp_path: Path) -> None:
    request_stop(tmp_path)
    assert json.loads((tmp_path / STOP_NAME).read_text())["requested_at"]


@pytest.mark.parametrize("make", [
    lambda path: path.write_text(""),
    lambda path: path.write_text("please stop"),
    lambda path: path.mkdir(),
    lambda path: path.symlink_to(path.parent / "nowhere"),
], ids=["empty file", "plain words", "a folder", "a dangling symlink"])
def test_only_existence_counts(tmp_path: Path, make) -> None:
    # A person may make the file by hand; whatever they make, the run stops.
    make(tmp_path / STOP_NAME)
    assert stop_requested(tmp_path) is True


def test_the_stop_file_is_private_to_its_owner(tmp_path: Path) -> None:
    request_stop(tmp_path, requested_at=NOW)
    assert stat.S_IMODE((tmp_path / STOP_NAME).stat().st_mode) == 0o600


def test_a_failed_write_leaves_no_temp_file_and_no_request(tmp_path: Path, monkeypatch) -> None:
    def crash(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError, match="disk full"):
        request_stop(tmp_path, requested_at=NOW)
    monkeypatch.undo()
    assert stop_requested(tmp_path) is False
    assert list(tmp_path.iterdir()) == []
