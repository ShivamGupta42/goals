import os

import pytest

from goals.checkpoint_workflows import HOST_SESSION_ENV_VARS


@pytest.fixture(autouse=True)
def _no_host_session(monkeypatch) -> None:
    """Keep tests hermetic when the suite itself runs inside an agent host.

    Claude Code exports its session id to the agent's shell, and checkpoints
    asked while it's set only accept replies from that session. Tests that
    exercise session binding set it explicitly.
    """
    for name in HOST_SESSION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Claude Code also marks its shells with CLAUDECODE; `goals run` refuses to start a run
    # where it is set, and the tests that check that set it themselves.
    monkeypatch.delenv("CLAUDECODE", raising=False)
    # A Codex shell marks itself with these; the tests that check that set them.
    for name in ("CODEX_THREAD_ID", "CODEX_SANDBOX"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _attended_by_default(monkeypatch) -> None:
    """Run every test attended unless it opts in.

    An unattended runner exports GOALS_UNATTENDED to the agent's shell; tests that
    exercise the stricter rules set it explicitly.
    """
    monkeypatch.delenv("GOALS_UNATTENDED", raising=False)


@pytest.fixture(autouse=True)
def _not_a_runner_step(monkeypatch) -> None:
    """Keep the reply hook recording when the suite runs inside a runner step.

    The runner exports GOALS_RUNNER_STEP to the sessions it drives, and while it
    is set the hook records nothing. Tests of that rule set it explicitly.
    """
    monkeypatch.delenv("GOALS_RUNNER_STEP", raising=False)
    # Every step (a reply step too) also carries GOALS_IN_RUN, and `goals run` refuses to
    # start a run where it is set; the tests that check that set it themselves.
    monkeypatch.delenv("GOALS_IN_RUN", raising=False)
    # Goals marks every command it runs as a check with GOALS_IN_CHECK, and refuses to verify,
    # review, accept or finish where it is set; the tests that check that set it themselves.
    monkeypatch.delenv("GOALS_IN_CHECK", raising=False)


@pytest.fixture(autouse=True)
def _private_goals_home(tmp_path_factory, monkeypatch) -> None:
    """Never write the real ~/.goals user memory from a test.

    Tests that care about the location set GOALS_HOME themselves (monkeypatch
    applies theirs after this one).
    """
    monkeypatch.setenv("GOALS_HOME", str(tmp_path_factory.mktemp("goals-home")))


@pytest.fixture(autouse=True)
def _private_home(tmp_path_factory, monkeypatch) -> None:
    """Never read or write the real ~/.claude from a test.

    Closing a question looks for the reply in Claude Code's transcripts, under
    CLAUDE_CONFIG_DIR and ~/.claude. Git still finds the person's own settings.
    """
    real = os.path.expanduser("~")
    if "GIT_CONFIG_GLOBAL" not in os.environ and os.path.exists(f"{real}/.gitconfig"):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", f"{real}/.gitconfig")
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
