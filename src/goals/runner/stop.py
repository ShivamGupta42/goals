"""Ask an unattended run to stop by leaving a file named STOP in its folder.

    request_stop(folder, "going out")   # from another terminal, while the run goes on
    if stop_requested(folder): ...      # the run checks before each step
    clear_stop(folder)                  # take the request back, or tidy up after the stop

Only whether something named STOP exists counts, so a person can also make it by
hand. What the file says (when, and why) is for people to read.

The loop (`goals.run_loop`) keeps it beside its lock, in the goal's own folder
(`.agent-workflow/goals/<goal id>/runs/`), so a stop request is per goal.

Standard library only, and no import from the rest of `goals`, like the session
starter and the ledger beside it.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

STOP_NAME = "STOP"


def request_stop(folder: Path, reason: str = "", *, requested_at: str | None = None) -> Path:
    """Leave a stop request in `folder` and return its path. Asking twice is fine.

    The file is written to a temp file beside it and renamed into place, so a
    reader never sees half of one, and it is private to its owner (mode 0600).
    `requested_at` defaults to the current UTC time.
    """
    folder.mkdir(parents=True, exist_ok=True)
    when = requested_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = json.dumps({"reason": reason, "requested_at": when}, sort_keys=True, indent=2) + "\n"
    path = folder / STOP_NAME
    fd, name = tempfile.mkstemp(dir=folder, prefix=f".{STOP_NAME}.", suffix=".tmp")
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
    return path


def stop_requested(folder: Path) -> bool:
    """True when anything named STOP is in `folder`: a file, a folder, even a broken link."""
    return os.path.lexists(folder / STOP_NAME)


def clear_stop(folder: Path) -> bool:
    """Remove the stop request. True when there was one to remove."""
    try:
        (folder / STOP_NAME).unlink()
    except FileNotFoundError:
        return False
    return True
