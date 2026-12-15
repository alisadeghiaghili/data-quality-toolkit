"""Session-scoped fixtures for the complete-feature acceptance suite.

The suite's shape: ONE real ``dqt profile`` run (a session fixture) whose
export every CLI assertion reads, ONE real database built from
``demo_assets.SEED_SQL``, and copies of that database for the demos that
mutate (cleansing, drift). Nothing is mocked: the CLI runs as a subprocess
exactly as an operator would, and the API facets call the real public
functions.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable

import pytest

from tests.acceptance.demo_assets import (
    BAD_DIMENSION_YAML,
    BAD_SEMANTICS_YAML,
    CLEAN_RULES_YAML,
    DEMO_RULES_YAML,
    PIPELINE_CONFIG_YAML,
    SEED_SQL,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _subprocess_env() -> dict[str, str]:
    """The environment a CLI subprocess needs, locally and in CI alike.

    CI installs the package editable (``pip install -e ".[dev,ui,pdf]"``),
    so PYTHONPATH is belt-and-braces: it points at the same ``src`` the
    editable install resolves to.
    """
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    src = REPO_ROOT / "src"
    if src.exists():
        env["PYTHONPATH"] = str(src)
    return env


@pytest.fixture(scope="session")
def assets_dir(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    """Write the suite's rule and config assets once per session."""
    directory = tmp_path_factory.mktemp("assets")
    (directory / "demo-rules.yaml").write_text(DEMO_RULES_YAML, encoding="utf-8")
    (directory / "clean-rules.yaml").write_text(CLEAN_RULES_YAML, encoding="utf-8")
    (directory / "bad-dimension.yaml").write_text(BAD_DIMENSION_YAML, encoding="utf-8")
    (directory / "bad-semantics.yaml").write_text(BAD_SEMANTICS_YAML, encoding="utf-8")
    (directory / "demo-config.yaml").write_text(
        PIPELINE_CONFIG_YAML.replace("{rules_path}", str(directory / "demo-rules.yaml")),
        encoding="utf-8",
    )
    return directory


@pytest.fixture(scope="session")
def demo_db(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    """Build the hand-seeded demo database once per session."""
    db_path = tmp_path_factory.mktemp("demo") / "dqt_demo.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(SEED_SQL)
        connection.commit()
    finally:
        connection.close()
    return db_path


@pytest.fixture(scope="session")
def run_cli() -> Callable[..., subprocess.CompletedProcess[str]]:
    """Run the real CLI as a subprocess, exactly as an operator would."""

    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "dqt", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_subprocess_env(),
            cwd=REPO_ROOT,
            timeout=300,
        )

    return _run


@pytest.fixture(scope="session")
def cli_profile(
    run_cli: Callable[..., subprocess.CompletedProcess[str]],
    assets_dir: pathlib.Path,
    demo_db: pathlib.Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, object]:
    """One full ``dqt profile`` run the whole CLI module reads from.

    Runs the real command with the real config (rules + monitoring), the
    real store, the real JSON export and a real report directory — then
    hands the parsed export to the tests. One run, one cost, every CLI
    assertion derived from the same artifact an operator would receive.
    """
    directory = tmp_path_factory.mktemp("profile")
    store = directory / "store.db"
    export_path = directory / "run-export.json"
    reports = directory / "reports"
    proc = run_cli(
        "profile",
        "--dsn",
        f"sqlite:///{demo_db}",
        "--config",
        str(assets_dir / "demo-config.yaml"),
        "--report-dir",
        str(reports),
        "--store",
        str(store),
        "--json-out",
        str(export_path),
    )
    html_reports = sorted(reports.glob("*.html")) if reports.exists() else []
    export = json.loads(export_path.read_text(encoding="utf-8")) if export_path.exists() else {}
    return {
        "proc": proc,
        "export": export,
        "report": html_reports[0] if html_reports else None,
        "store": store,
        "dir": directory,
    }


@pytest.fixture
def demo_db_copy(demo_db: pathlib.Path, tmp_path: pathlib.Path) -> pathlib.Path:
    """A writable copy of the demo database, for the mutating demos."""
    copy = tmp_path / "dqt_demo_copy.db"
    shutil.copy(demo_db, copy)
    return copy
