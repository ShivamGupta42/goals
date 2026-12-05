from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from goals.storage import GoalsError


def run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def git_root(cwd: Path) -> Path:
    result = run_git(["rev-parse", "--show-toplevel"], cwd, check=False)
    if result.returncode == 0:
        return Path(result.stdout.strip()).resolve()
    # Only claim "not a repository" when git actually said so; surface any other
    # failure (corrupt repo, permissions, bad $GIT_DIR) with git's own message
    # instead of mislabeling it.
    detail = result.stderr.strip()
    if "not a git repository" in detail.lower():
        raise GoalsError(
            f"Not inside a git repository: {cwd}\n"
            "Goals tracks work per git repo. Run goals from your project's repo as one call, "
            f"`cd <repo> && goals <command>` ({NO_CARRY_OVER}), or run `git init` and make "
            "a first commit, then try again."
        )
    raise GoalsError(f"git could not resolve the repository at {cwd}: {detail or 'unknown error'}")


#: Branch names goals treats as a protected base checkout — never worked in
#: place; a goal on one of these always gets its own worktree.
DEFAULT_BRANCHES = frozenset({"main", "master"})

#: Said next to every one-call `goals` command, because an agent's shell does not keep a
#: bare `cd` for its next command.
NO_CARRY_OVER = "a separate `cd` does not carry over to the next command"

#: Said next to every `git -C` form: Claude Code refuses a call holding both a `cd` and git,
#: and `git -C` does not help (a refused call in the 2026-12-05 bench pass held both).
GIT_ALONE = "in a call of its own, because Claude Code refuses a call with both a `cd` and git"


def goals_in(folder: Path | str, command: str) -> str:
    """The one-call form that runs a `goals` command in ``folder``: ``cd <folder> && <command>``.

    This is the one form that works under Claude Code. `goals` acts on the folder it runs
    in, and a bare `cd` in an earlier call is gone by the next one; `sh -c`, `env -C` and a
    `( )` group are refused. Never use it for git: Claude Code refuses a `cd` ahead of
    `git`, so git runs as ``git -C <folder> ...`` in a call without any `cd`.
    """
    return f"cd {shlex.quote(str(folder))} && {command}"


def git_in(folder: Path | str) -> str:
    """``git -C <folder>``: git in another folder with no `cd` (see :func:`goals_in`)."""
    return f"git -C {shlex.quote(str(folder))}"


def find_git_root(cwd: Path) -> Path | None:
    """Return the git repo root for ``cwd``, or ``None`` if not in a git repo.

    The non-raising counterpart of :func:`git_root`, used to decide between
    git and non-git (in-place) workspace modes.
    """
    result = run_git(["rev-parse", "--show-toplevel"], cwd, check=False)
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip()).resolve()


def list_worktrees(repo: Path) -> list[dict[str, str | Path]]:
    """Parse ``git worktree list --porcelain`` into records.

    Each record has a ``path`` (Path) and, when present, ``head`` and ``branch``.
    The single source of truth for worktree enumeration, shared by goal-location
    hints and merge-readiness scanning. Returns ``[]`` if git is unavailable or
    the command fails.
    """
    try:
        result = run_git(["worktree", "list", "--porcelain"], repo, check=False)
    except OSError:
        return []
    if result.returncode != 0:
        return []
    records: list[dict[str, str | Path]] = []
    current: dict[str, str | Path] = {}
    for line in result.stdout.splitlines():
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            if current:
                records.append(current)
            current = {"path": Path(value)}
        elif key == "HEAD":
            current["head"] = value[:12]
        elif key == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif key == "detached":
            current["branch"] = "(detached)"
    if current:
        records.append(current)
    return records


def goal_worktrees(repo: Path) -> list[Path]:
    """Return paths of linked worktrees that actually hold goal state.

    Used to point a user who ran a command from the base checkout at the
    worktree where their goal lives.
    """
    found: list[Path] = []
    for record in list_worktrees(repo):
        worktree = record["path"]
        if not isinstance(worktree, Path):
            continue
        goals_dir = worktree / ".agent-workflow" / "goals"
        if not goals_dir.is_dir():
            continue
        if any((child / "goal.json").exists() for child in goals_dir.iterdir() if child.is_dir()):
            found.append(worktree)
    return found


def git_path(repo: Path, path: str) -> Path:
    result = run_git(["rev-parse", "--git-path", path], repo)
    value = Path(result.stdout.strip())
    return value if value.is_absolute() else (repo / value).resolve()


def current_branch(repo: Path) -> str:
    result = run_git(["branch", "--show-current"], repo)
    branch = result.stdout.strip()
    if not branch:
        raise GoalsError(
            "Refusing to run on a detached HEAD. Check out a branch first "
            "(e.g. `git switch -c my-branch`)."
        )
    return branch


def require_clean_repo(
    repo: Path, *, ignored_prefixes: tuple[str, ...] = (), allow_untracked: bool = False
) -> None:
    """Refuse a repo with uncommitted changes. ``allow_untracked`` lets untracked files through
    (a new worktree is cut from HEAD, so they stay behind in this checkout and block nothing)."""
    result = run_git(["status", "--porcelain"], repo)
    dirty = [
        line
        for line in result.stdout.splitlines()
        if line
        and not (allow_untracked and line.startswith("??"))
        and not _ignored_status_line(line, ignored_prefixes)
    ]
    if dirty:
        raise GoalsError(
            "Refusing to create a goal from a dirty working tree. Commit or stash "
            "your changes first (`git status` to see them)."
        )


def untracked_paths(repo: Path, *, ignored_prefixes: tuple[str, ...] = ()) -> list[str]:
    """Untracked files, each file inside a new folder named, minus Goals' own folders.

    Lists only. A failure to list returns ``[]``, so a courtesy message can never fail a
    start that already succeeded. ``-z`` output is neither quoted nor split on line
    separators, so any file name comes back exactly.
    """
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=repo,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    fields = result.stdout.decode("utf-8", errors="replace").split("\0")
    names: list[str] = []
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:  # the empty piece after the last NUL
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:  # a rename or copy is followed by its source path
            index += 1
        if status == "??" and not _matches_prefix(path, ignored_prefixes):
            names.append(path)
    return names


def has_commits(repo: Path) -> bool:
    result = run_git(["rev-parse", "--verify", "HEAD"], repo, check=False)
    return result.returncode == 0


def _ignored_status_line(line: str, ignored_prefixes: tuple[str, ...]) -> bool:
    if not ignored_prefixes:
        return False
    paths = _status_paths(line)
    return bool(paths) and all(_matches_prefix(path, ignored_prefixes) for path in paths)


def _status_paths(line: str) -> list[str]:
    payload = line[3:] if len(line) > 3 else ""
    if not payload:
        return []
    return [_clean_status_path(path) for path in payload.split(" -> ")]


def _clean_status_path(path: str) -> str:
    return path.strip().strip('"').removeprefix("./")


def _matches_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        normalized = prefix.strip().removeprefix("./")
        if not normalized:
            continue
        directory = normalized if normalized.endswith("/") else f"{normalized}/"
        if path == normalized.rstrip("/") or path.startswith(directory):
            return True
    return False


def slugify(text: str, max_len: int = 32) -> str:
    """A short, readable slug for branch/worktree/goal-id names.

    Keeps whole words up to ``max_len`` so names never truncate mid-word (the old
    48-char hard cut produced things like ``…divides-a-bill-b``). Collisions are
    handled by the callers, which refuse or error clearly rather than corrupt.
    """
    words = re.sub(r"[^a-zA-Z0-9]+", " ", text.lower()).split()
    slug = ""
    for word in words:
        candidate = f"{slug}-{word}" if slug else word
        if slug and len(candidate) > max_len:
            break
        slug = candidate
    return slug[:max_len] or "goal"


def create_worktree(repo: Path, goal_id: str, objective: str) -> tuple[Path, str]:
    branch = f"goal/{goal_id}"
    worktree = repo.parent / f"{repo.name}-{goal_id}"
    if worktree.exists():
        raise GoalsError(
            f"Worktree path already exists: {worktree}\n"
            "A goal for this objective may already exist: run "
            f"`{goals_in(worktree, 'goals next')}`, or remove it with "
            f"`git worktree remove {worktree}`."
        )
    existing = run_git(["branch", "--list", branch], repo).stdout.strip()
    if existing:
        raise GoalsError(
            f"Branch already exists: {branch}\n"
            "A goal for this objective may already exist. Delete the branch with "
            f"`git branch -D {branch}`, or start with a different objective."
        )
    run_git(["worktree", "add", "-b", branch, str(worktree)], repo)
    return worktree.resolve(), branch


def source_commit(repo: Path) -> str:
    result = run_git(["rev-parse", "--short", "HEAD"], repo, check=False)
    return result.stdout.strip() if result.returncode == 0 else "none"
