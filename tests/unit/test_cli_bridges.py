"""The ``dqt profile`` sibling-bridge flags (parity DQT-15).

``--bridge-missingly`` and ``--bridge-veridist`` fold a sibling analyser's
findings into the run's report. These tests drive the CLI helpers directly --
``_bridge_veridist``, ``_bridge_missingly``, ``_run_sibling_bridges`` -- with a
fake sibling module and a real SQLite file, so the orchestration (attach,
re-render, skip-gracefully-when-absent, refuse-a-bad-spec) is proved without a
full pipeline run or the real sibling packages.

The bridges themselves are held by ``tests/unit/bridges/``; this file is about
the CLI layer's job: wiring the flags, re-rendering the report the pipeline
already wrote, and never letting a sibling's absence or failure touch the
run's exit code.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from dqt import cli
from dqt.common.models import ConnectionConfig, PipelineResult, TableResult
from dqt.sql.reports import generate_html_report

NUMERIC_DB = """
    CREATE TABLE orders (id INTEGER PRIMARY KEY, amount REAL);
    INSERT INTO orders (id, amount) VALUES (1, 10.0), (2, 20.0), (3, 30.0), (4, 40.0);
"""


class _ExactLifetime:
    def __init__(self, *, time: float) -> None:
        self.time = time


class _RightCensoredLifetime:
    def __init__(self, *, time: float) -> None:
        self.time = time


@pytest.fixture
def fake_veridist(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """Install a stand-in ``veridist`` that fits successfully."""
    module = ModuleType("veridist")
    module.ExactLifetime = _ExactLifetime  # type: ignore[attr-defined]
    module.RightCensoredLifetime = _RightCensoredLifetime  # type: ignore[attr-defined]

    def fit(family: str, observations: object, /, **options: object) -> object:
        obs = list(observations)  # type: ignore[arg-type]
        return type(
            "FitSuccess",
            (),
            {
                "family": family,
                "parameters": {"mu_log": 1.5, "sigma_log": 0.4},
                "log_likelihood": -12.5,
                "observation_count": len(obs),
                "event_count": len(obs),
                "censored_count": 0,
                "converged": True,
            },
        )()

    module.fit = fit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "veridist", module)
    yield module


@pytest.fixture
def fake_missingly(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """Install a stand-in ``missingly`` whose summary pandas can build."""
    module = ModuleType("missingly")

    def miss_var_summary(frame: pd.DataFrame) -> pd.DataFrame:
        counts = frame.isnull().sum()
        return pd.DataFrame(
            {
                "variable": frame.columns,
                "n_miss": counts.values,
                "pct_miss": (counts / len(frame) * 100).values,
            }
        )

    module.miss_var_summary = miss_var_summary  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "missingly", module)
    yield module


def _result_with_orders() -> PipelineResult:
    """A run result carrying one profiled table."""
    return PipelineResult(
        run_id="run-1",
        connection_id="c1",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        ended_at=datetime(2026, 1, 1, tzinfo=UTC),
        status="success",
        tables={"main.orders": TableResult(schema_name="main", table_name="orders")},
    )


class TestBridgeVeridistFlag:
    def test_a_well_formed_spec_attaches_a_fit(
        self, make_sqlite_db, fake_veridist: ModuleType
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_veridist("orders.amount", config, result)

        assert attached is True
        assert "orders.amount" in result.external_analyses["veridist"]

    def test_a_schema_qualified_spec_is_parsed(
        self, make_sqlite_db, fake_veridist: ModuleType
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_veridist("main.orders.amount", config, result)

        assert attached is True
        assert "main.orders.amount" in result.external_analyses["veridist"]

    def test_a_bad_spec_is_refused(
        self, make_sqlite_db, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_veridist("nope", config, result)

        assert attached is False
        assert "TABLE.COLUMN" in capsys.readouterr().err

    def test_an_absent_sibling_skips_gracefully(
        self, make_sqlite_db, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        monkeypatch.setitem(sys.modules, "veridist", None)
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_veridist("orders.amount", config, result)

        assert attached is False
        assert "bridges" in capsys.readouterr().err

    def test_a_sibling_failure_is_not_fatal(
        self, make_sqlite_db, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        # A veridist that raises for a reason other than absence is recorded
        # and skipped -- the run has already succeeded.
        module = ModuleType("veridist")
        module.ExactLifetime = _ExactLifetime  # type: ignore[attr-defined]
        module.RightCensoredLifetime = _RightCensoredLifetime  # type: ignore[attr-defined]

        def exploding_fit(family: str, observations: object, /, **options: object) -> None:
            raise RuntimeError("optimiser exploded")

        module.fit = exploding_fit  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "veridist", module)
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_veridist("orders.amount", config, result)

        assert attached is False
        assert "optimiser exploded" in capsys.readouterr().err


class TestBridgeMissinglyFlag:
    def test_an_absent_sibling_skips_gracefully(
        self, make_sqlite_db, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        monkeypatch.setitem(sys.modules, "missingly", None)
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_missingly(config, result)

        assert attached is False
        assert "bridges" in capsys.readouterr().err

    def test_a_present_sibling_attaches_per_table(
        self, make_sqlite_db, fake_missingly: ModuleType
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()

        attached = cli._bridge_missingly(config, result)

        assert attached is True
        assert "missingly" in result.external_analyses
        assert "main.orders" in result.external_analyses["missingly"]

    def test_a_table_that_cannot_be_read_is_skipped(
        self, make_sqlite_db, fake_missingly: ModuleType, capsys
    ) -> None:
        # The result names a table the database does not have: the read fails,
        # the failure is reported, and the bridge moves on rather than dying.
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = PipelineResult(
            run_id="run-1",
            connection_id="c1",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            ended_at=datetime(2026, 1, 1, tzinfo=UTC),
            status="success",
            tables={"main.ghost": TableResult(schema_name="main", table_name="ghost")},
        )

        attached = cli._bridge_missingly(config, result)

        assert attached is False
        assert "ghost" in capsys.readouterr().err


class TestRunSiblingBridges:
    def test_a_veridist_fit_reaches_the_re_rendered_report(
        self, make_sqlite_db, fake_veridist: ModuleType, tmp_path: Path
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()
        report_path = tmp_path / "report.html"
        generate_html_report(result, report_path)  # the pipeline's own report

        args = argparse.Namespace(
            bridge_missingly=False, bridge_veridist="orders.amount", language="en"
        )
        cli._run_sibling_bridges(args, config, result, report_path)

        html = report_path.read_text(encoding="utf-8")
        assert "Distribution fit" in html
        assert "lognormal" in html

    def test_no_flags_attaches_nothing_and_re_renders_nothing(
        self, make_sqlite_db, tmp_path: Path
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()
        report_path = tmp_path / "report.html"
        generate_html_report(result, report_path)
        before = report_path.read_text(encoding="utf-8")

        args = argparse.Namespace(bridge_missingly=False, bridge_veridist=None, language="en")
        cli._run_sibling_bridges(args, config, result, report_path)

        assert report_path.read_text(encoding="utf-8") == before
        assert result.external_analyses == {}

    def test_a_missingly_flag_re_renders_with_the_missingness_panel(
        self, make_sqlite_db, fake_missingly: ModuleType, tmp_path: Path
    ) -> None:
        db = make_sqlite_db("orders.db", NUMERIC_DB)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")
        result = _result_with_orders()
        report_path = tmp_path / "report.html"
        generate_html_report(result, report_path)

        args = argparse.Namespace(bridge_missingly=True, bridge_veridist=None, language="en")
        cli._run_sibling_bridges(args, config, result, report_path)

        html = report_path.read_text(encoding="utf-8")
        assert "Missing Data" in html
