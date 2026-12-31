"""Look for a recorded reply in the transcript Claude Code itself writes.

The reply hook takes any caller, so a shell can record a reply nobody typed (issue #94). Claude
Code also writes every prompt it receives to its own file for the session,
`<config folder>/projects/<folder>/<session id>.jsonl`. A piped reply is not in there.

That format is Claude Code's own and undocumented; what is read here was measured on version
2.1.358. When it changes so that no prompt is recognised any more, the answer is "cannot_tell",
and a question then closes on its reply as it did before this check, with a mark.

It is a guard against a one-line forgery, not a lock: an agent that resumes its own session with
`claude -p`, types through a pseudo-terminal or writes to the transcript gets past it.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from goals.checkpoints import reply_as_recorded

#: Claude Code writes in batches: 130 ms was the longest a prompt took to show in a file.
WAIT_SECONDS = 2.0
_LOOK_EVERY = 0.1
#: A transcript keeps whole milliseconds. No more than that: with a wider margin, the prompt
#: that answered one question would also answer the next, asked right after it.
_TOLERANCE = timedelta(milliseconds=1)
#: The `origin.kind` of a turn nobody typed: a finished task, another agent session, the
#: host itself, a plugin. A person's is "human", or there is none.
_AUTOMATIC = frozenset({"task-notification", "peer", "auto-continuation", "plugin"})
#: The `promptSource` of a `user` line that also has an `enqueue` line: typed while the agent
#: worked, and every prompt of `claude -p`.
_QUEUED_SOURCES = frozenset({"queued", "sdk"})
_LONG_AGO = datetime.min.replace(tzinfo=timezone.utc)

Found = Literal["found", "contradicted", "cannot_tell"]


def look_for_reply(
    session_id: str,
    reply: str,
    asked_at: str,
    recorded_at: str,
    *,
    used: int = 0,
    wait: float = WAIT_SECONDS,
) -> Found:
    """Whether the session's transcript holds `reply` as a prompt dated since `asked_at`, more
    often than the `used` times it already closed another question.

    - "found": it does. Looks again for up to `wait` seconds while it does not.
    - "contradicted": it does not, though the session is being saved (a line is dated after
      `recorded_at`, when the hook recorded the reply, or a tool call is still running, as the
      one that closes the question is) and its newest lines are in a form this code reads.
    - "cannot_tell": anything else. There is no transcript, it can't be read, it stopped before
      the reply, its form is new, or the reply stands under an origin this code does not know.
    """
    since, recorded = _moment(asked_at), _moment(recorded_at)
    paths = _transcripts(session_id)
    if since is None or recorded is None or not paths:
        return "cannot_tell"
    seen, read_to = _Seen(reply_as_recorded(reply), since, recorded), dict.fromkeys(paths, 0)
    give_up = time.monotonic() + wait
    while True:
        last_look = time.monotonic() >= give_up
        for path in paths:
            for line in _new_lines(path, read_to):
                seen.add(line)
        if seen.prompts > used:
            return "found"
        if last_look:
            return "contradicted" if seen.speaks_for_the_session else "cannot_tell"
        time.sleep(_LOOK_EVERY)


@dataclass
class _Seen:
    """What the lines read so far say about one reply."""

    wanted: str
    since: datetime
    recorded: datetime
    #: Lines that hold the reply since the question: "plain", "delivered" (from the queue),
    #: "enqueued", "automatic" (nobody typed it) or "unknown" (an origin not known here).
    holding: Counter[str] = field(default_factory=Counter)
    line_after: bool = False
    #: The newest message of the agent (its time and id), and its tool calls with no result yet.
    #: Not those of an older one: a crash leaves a call open for good.
    turn: tuple[datetime, object] = (_LONG_AGO, None)
    running: set[object] = field(default_factory=set)
    #: The version on the latest line that has one, and those whose prompts are recognised.
    version: tuple[datetime, str] = (_LONG_AGO, "")
    read: set[str] = field(default_factory=set)

    @property
    def prompts(self) -> int:
        """How often the person sent it. A queued prompt has an `enqueue` line at once and
        another when it is delivered, so the two are one; so has a scheduled one."""
        queued = max(self.holding["enqueued"] - self.holding["automatic"], self.holding["delivered"])
        return self.holding["plain"] + queued

    @property
    def speaks_for_the_session(self) -> bool:
        readable = self.version[1] in self.read if self.version[1] else bool(self.read)
        saved = self.line_after or bool(self.running)
        return readable and saved and not self.holding["unknown"]

    def add(self, line: dict) -> None:
        written = _moment(line.get("timestamp"))
        if written is None:
            return
        self.line_after = self.line_after or written > self.recorded
        version = line.get("version") if isinstance(line.get("version"), str) else ""
        if version:
            self.version = max(self.version, (written, version))
        if not line.get("isSidechain"):
            self._follow_calls(line, written)
        kind, origin, content = _prompt(line)
        texts = _texts(content)
        if not texts or line.get("isSidechain"):
            return
        if line.get("isMeta") or origin in _AUTOMATIC:
            kind = "automatic"
        elif origin != "human":
            kind = "unknown"
        else:
            self.read.add(version)
        sent = _typed_at(line) or written
        if sent >= self.since - _TOLERANCE and self.wanted in map(reply_as_recorded, texts):
            self.holding[kind] += 1


    def _follow_calls(self, line: dict, written: datetime) -> None:
        message = line.get("message")
        if not isinstance(message, dict):
            return
        if line.get("type") == "assistant" and written >= self.turn[0]:
            if message.get("id") != self.turn[1]:
                self.running.clear()
            self.turn = (written, message.get("id"))
            self.running |= {b.get("id") for b in _blocks(message, "tool_use")}
        self.running -= {b.get("tool_use_id") for b in _blocks(message, "tool_result")}


def _blocks(message: dict, kind: str) -> list[dict]:
    content = message.get("content")
    blocks = content if isinstance(content, list) else []
    return [b for b in blocks if isinstance(b, dict) and b.get("type") == kind]


def _transcripts(session_id: str) -> list[Path]:
    """The session's files, found by its id: whoever writes the hook's payload also writes the
    path in it, so that path is not used. A file two paths lead to is there once."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return []
    folders = {Path.home() / ".claude"}
    if configured := os.environ.get("CLAUDE_CONFIG_DIR"):
        folders.add(Path(configured))
    found = (path for folder in folders for path in folder.glob(f"projects/*/{session_id}.jsonl"))
    return list({path.resolve() for path in found})


def _new_lines(path: Path, read_to: dict[Path, int]) -> Iterator[dict]:
    """The whole lines added to `path` since the last look, those that are JSON objects."""
    try:
        with path.open("rb") as handle:
            handle.seek(read_to[path])
            for raw in handle:
                if not raw.endswith(b"\n"):
                    return  # still being written: read it whole at the next look
                read_to[path] += len(raw)
                try:
                    line = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(line, dict):
                    yield line
    except OSError:
        return


def _prompt(line: dict) -> tuple[str, object, object]:
    """Which kind of prompt line this is, its origin ("human" when it names none) and what it
    holds; the last is None for any other line."""
    message, attachment = line.get("message"), line.get("attachment")
    kind, origin, content = "", line.get("origin"), None
    if line.get("type") == "user" and isinstance(message, dict):
        kind = "delivered" if line.get("promptSource") in _QUEUED_SOURCES else "plain"
        content = message.get("content")
    elif line.get("type") == "queue-operation" and line.get("operation") == "enqueue":
        kind, content = "enqueued", line.get("content")
    elif isinstance(attachment, dict) and attachment.get("type") == "queued_command":
        kind, content = "delivered", attachment.get("prompt")
        origin = attachment.get("origin")
    return kind, origin.get("kind") if isinstance(origin, dict) else "human", content


def _typed_at(line: dict) -> datetime | None:
    """When a queued prompt was sent: its own line is dated when it was delivered."""
    sent = line.get("sentAtMs")
    try:
        return datetime.fromtimestamp(sent / 1000, timezone.utc) if isinstance(sent, int) else None
    except (OverflowError, OSError, ValueError):
        return None


def _texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if any(block.get("type") == "tool_result" for block in blocks):
        return []
    texts = [b["text"] for b in blocks if isinstance(b.get("text"), str)]
    return ["\n".join(texts), *texts] if texts else []


def _moment(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment if moment is not None and moment.tzinfo is not None else None
