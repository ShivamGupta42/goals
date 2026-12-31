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
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from goals.checkpoints import reply_as_recorded

#: Claude Code writes in batches: 130 ms was the longest a prompt took to show in a file.
WAIT_SECONDS = 2.0
_LOOK_EVERY = 0.1
#: A transcript keeps whole milliseconds. No more than that: with a wider margin, the prompt
#: that answered one question would also answer the next, asked right after it.
_TOLERANCE = timedelta(milliseconds=1)
#: One of these is in every line that can hold a prompt; the rest is not parsed.
_MAY_HOLD_A_PROMPT = (b'"user"', b'"queued_command"', b'"enqueue"')
#: The `origin.kind` of a turn nobody typed: a finished task, another agent session, the
#: host itself, a plugin. A person's is "human", or there is none.
_AUTOMATIC = frozenset({"task-notification", "peer", "auto-continuation", "plugin"})

Found = Literal["found", "contradicted", "cannot_tell"]


def look_for_reply(
    session_id: str, reply: str, asked_at: str, *, wait: float = WAIT_SECONDS
) -> Found:
    """Whether the session's transcript holds `reply` as a prompt dated since `asked_at`.

    - "found": it does. Looks again for up to `wait` seconds while it does not.
    - "contradicted": the transcript holds prompts, and none of them is this reply.
    - "cannot_tell": there is no transcript, it can't be read, no line in it is one this code
      recognises as a prompt, or the reply stands under an origin this code does not know.
    """
    since = _moment(asked_at)
    paths = _transcripts(session_id)
    if since is None or not paths:
        return "cannot_tell"
    wanted, read_to = reply_as_recorded(reply), dict.fromkeys(paths, 0)
    recognised = unsure = False
    give_up = time.monotonic() + wait
    while True:
        last_look = time.monotonic() >= give_up
        for path in paths:
            for texts, sent, known in _new_prompts(path, read_to):
                recognised = recognised or known
                if sent >= since - _TOLERANCE and wanted in map(reply_as_recorded, texts):
                    if known:
                        return "found"
                    unsure = True
        if last_look:
            return "contradicted" if recognised and not unsure else "cannot_tell"
        time.sleep(_LOOK_EVERY)


def _transcripts(session_id: str) -> list[Path]:
    """The session's files, found by its id: whoever writes the hook's payload also writes the
    path in it, so that path is not used."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return []
    folders = {Path.home() / ".claude"}
    if configured := os.environ.get("CLAUDE_CONFIG_DIR"):
        folders.add(Path(configured))
    return [path for folder in folders for path in folder.glob(f"projects/*/{session_id}.jsonl")]


def _new_prompts(
    path: Path, read_to: dict[Path, int]
) -> Iterator[tuple[list[str], datetime, bool]]:
    """The prompts in the whole lines added to `path` since the last look."""
    try:
        with path.open("rb") as handle:
            handle.seek(read_to[path])
            for raw in handle:
                if not raw.endswith(b"\n"):
                    return  # still being written: read it whole at the next look
                read_to[path] += len(raw)
                if any(word in raw for word in _MAY_HOLD_A_PROMPT):
                    if prompt := _prompt(raw):
                        yield prompt
    except OSError:
        return


def _prompt(raw: bytes) -> tuple[list[str], datetime, bool] | None:
    """The words of a line that is a prompt (whole, and each text block), its time, and
    whether this code knows its origin."""
    try:
        line = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(line, dict) or line.get("isMeta") or line.get("isSidechain"):
        return None
    message, attachment = line.get("message"), line.get("attachment")
    origin, content = line.get("origin"), None
    if line.get("type") == "user" and isinstance(message, dict):
        content = message.get("content")
    elif line.get("type") == "queue-operation" and line.get("operation") == "enqueue":
        content = line.get("content")
    elif isinstance(attachment, dict) and attachment.get("type") == "queued_command":
        origin, content = attachment.get("origin"), attachment.get("prompt")
    kind = origin.get("kind") if isinstance(origin, dict) else "human"
    if kind in _AUTOMATIC:
        return None
    sent, texts = _moment(line.get("timestamp")), _texts(content)
    return (texts, sent, kind == "human") if sent is not None and texts else None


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
