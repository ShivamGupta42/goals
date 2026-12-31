import tomllib
from importlib.metadata import version
from pathlib import Path

from typer.testing import CliRunner

import goals
from goals.cli import app

REPO = Path(__file__).resolve().parents[1]


def test_version_flag_prints_the_installed_version():
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0, result.output
    assert result.output == f"goals {version('goals')}\n"


def test_package_version_matches_pyproject():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert goals.__version__ == project["version"]
