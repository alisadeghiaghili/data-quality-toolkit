"""The veridist bridge (parity DQT-15).

`veridist` is not installed in DQT's test environment, so every test here
injects a stand-in module through ``sys.modules`` -- mirroring the signatures
verified against veridist 2.5.0's source (``fit(family, observations, /)``,
``ExactLifetime(time=)`` / ``RightCensoredLifetime(time=)``, and the
value-family pair). The stand-in is the "real signature contract": the tests
assert the bridge calls ``fit`` positionally with the family and builds the
observation class the family actually accepts, so a drift between the bridge
and veridist's API fails here rather than on a DBA's machine.

The sampling tests need no stand-in -- ``sample_numeric_column`` reads SQL and
never imports veridist -- so they run against a real SQLite file, which is
where the quoting and NULL-accounting claims are actually proved.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from dqt.bridges.veridist import (
    VeridistBridge,
    attach_veridist_result,
    run_veridist,
    sample_numeric_column,
)
from dqt.common.models import ConnectionConfig, PipelineResult

ORDERS = """
    CREATE TABLE orders (id INTEGER PRIMARY KEY, amount REAL, churned INTEGER);
    INSERT INTO orders (id, amount, churned) VALUES (1, 10.0, 1);
    INSERT INTO orders (id, amount, churned) VALUES (2, 20.0, 0);
    INSERT INTO orders (id, amount, churned) VALUES (3, NULL, 1);
    INSERT INTO orders (id, amount, churned) VALUES (4, 40.0, 1);
"""


class _ExactLifetime:
    """Stand-in for ``veridist.ExactLifetime`` (a lifetime-family observation)."""

    def __init__(self, *, time: float) -> None:
        self.time = time


class _RightCensoredLifetime:
    """Stand-in for ``veridist.RightCensoredLifetime``."""

    def __init__(self, *, time: float) -> None:
        self.time = time


class _ExactValue:
    """Stand-in for ``veridist.ExactValue`` (a value-family observation)."""

    def __init__(self, *, value: float) -> None:
        self.value = value


class _RightCensoredValue:
    """Stand-in for ``veridist.RightCensoredValue``."""

    def __init__(self, *, value: float) -> None:
        self.value = value


@pytest.fixture
def fake_veridist(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """Install a stand-in ``veridist`` mirroring the verified 2.5.0 API.

    Args:
        monkeypatch: pytest monkeypatch fixture.

    Yields:
        The injected module, so a test can assert what it was called with.

    Example:
        def test_something(fake_veridist):
            run_veridist(sample, table_name="t", column_name="c")
    """
    module = ModuleType("veridist")
    module.calls = []  # type: ignore[attr-defined]
    module.ExactLifetime = _ExactLifetime  # type: ignore[attr-defined]
    module.RightCensoredLifetime = _RightCensoredLifetime  # type: ignore[attr-defined]
    module.ExactValue = _ExactValue  # type: ignore[attr-defined]
    module.RightCensoredValue = _RightCensoredValue  # type: ignore[attr-defined]

    def fit(family: str, observations: object, /, **options: object) -> object:
        obs = list(observations)  # type: ignore[arg-type]
        module.calls.append(("fit", family, obs))  # type: ignore[attr-defined]
        event = sum(1 for o in obs if isinstance(o, (_ExactLifetime, _ExactValue)))
        censored = sum(
            1 for o in obs if isinstance(o, (_RightCensoredLifetime, _RightCensoredValue))
        )
        return SimpleNamespace(
            family=family,
            parameters={"mu_log": 1.5, "sigma_log": 0.4},
            log_likelihood=-12.5,
            observation_count=event + censored,
            event_count=event,
            censored_count=censored,
            converged=True,
        )

    module.fit = fit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "veridist", module)
    yield module


class TestSampling:
    """``sample_numeric_column`` reads SQL and never imports veridist."""

    def test_values_are_read_and_nulls_counted(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        db = make_sqlite_db("orders.db", ORDERS)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")

        sample = sample_numeric_column(config, "orders", "amount")

        assert sample["values"] == [10.0, 20.0, 40.0]
        assert sample["null_count"] == 1
        assert sample["sampled_rows"] == 4
        assert sample["censored"] == [False, False, False]

    def test_status_column_marks_censoring(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        # The convention: truthy status is an exact event, falsy is censored.
        # churned is 1, 0, 1 for the three non-NULL amounts.
        db = make_sqlite_db("orders2.db", ORDERS)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")

        sample = sample_numeric_column(config, "orders", "amount", status_column="churned")

        assert sample["values"] == [10.0, 20.0, 40.0]
        assert sample["censored"] == [False, True, False]
        assert sample["null_count"] == 1

    def test_a_null_value_is_never_censored(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        # Row 3 has a NULL amount and a truthy status: it is skipped as a
        # missing measurement, not censored at a bound it does not have.
        db = make_sqlite_db("orders3.db", ORDERS)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")

        sample = sample_numeric_column(config, "orders", "amount", status_column="churned")

        assert len(sample["values"]) == 3
        assert sample["null_count"] == 1

    def test_the_read_is_bounded(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        db = make_sqlite_db("orders4.db", ORDERS)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")

        sample = sample_numeric_column(config, "orders", "amount", limit=2)

        assert sample["sampled_rows"] == 2

    def test_identifiers_are_quoted_not_interpolated(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        # A column name that is only legal when quoted. Interpolated raw it
        # would be a syntax error (or worse); quoted through the dialect it
        # reads cleanly. This is the SQL-safety rule, proved at the bridge.
        sql = (
            'CREATE TABLE quoted ("order count" REAL);'
            'INSERT INTO quoted ("order count") VALUES (5.0);'
        )
        db = make_sqlite_db("quoted.db", sql)
        config = ConnectionConfig(id="t", dsn=f"sqlite:///{db}")

        sample = sample_numeric_column(config, "quoted", "order count")

        assert sample["values"] == [5.0]


class TestRunVeridist:
    def test_lognormal_builds_lifetime_observations_with_time(
        self, fake_veridist: ModuleType
    ) -> None:
        sample = {
            "values": [10.0, 20.0, 40.0],
            "censored": [False, False, False],
            "null_count": 1,
            "sampled_rows": 4,
        }

        analysis = run_veridist(
            sample, table_name="orders", column_name="amount", schema_name="main"
        )

        # The real signature contract: fit(family, observations) positionally,
        # observations are ExactLifetime carrying `time`.
        call = fake_veridist.calls[0]  # type: ignore[attr-defined]
        assert call[0] == "fit"
        assert call[1] == "lognormal"
        observations = call[2]
        assert all(isinstance(o, _ExactLifetime) for o in observations)
        assert [o.time for o in observations] == [10.0, 20.0, 40.0]

        assert analysis["analyzer"] == "veridist"
        assert analysis["family"] == "lognormal"
        assert analysis["fit_succeeded"] is True
        assert analysis["converged"] is True
        assert analysis["parameters"] == {"mu_log": 1.5, "sigma_log": 0.4}
        assert analysis["event_count"] == 3
        assert analysis["censored_count"] == 0
        assert analysis["null_count"] == 1

    def test_censored_rows_become_right_censored_observations(
        self, fake_veridist: ModuleType
    ) -> None:
        sample = {
            "values": [10.0, 20.0],
            "censored": [False, True],
            "null_count": 0,
            "sampled_rows": 2,
        }

        analysis = run_veridist(sample, table_name="t", column_name="c")

        observations = fake_veridist.calls[0][2]  # type: ignore[attr-defined]
        assert isinstance(observations[0], _ExactLifetime)
        assert isinstance(observations[1], _RightCensoredLifetime)
        assert analysis["event_count"] == 1
        assert analysis["censored_count"] == 1

    def test_a_value_family_builds_value_observations(self, fake_veridist: ModuleType) -> None:
        sample = {
            "values": [1.0, 2.0],
            "censored": [False, True],
            "null_count": 0,
            "sampled_rows": 2,
        }

        run_veridist(sample, table_name="t", column_name="c", family="normal")

        observations = fake_veridist.calls[0][2]  # type: ignore[attr-defined]
        assert isinstance(observations[0], _ExactValue)
        assert isinstance(observations[1], _RightCensoredValue)
        assert observations[0].value == 1.0

    def test_a_fit_failure_is_recorded_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        module = ModuleType("veridist")
        module.ExactLifetime = _ExactLifetime  # type: ignore[attr-defined]
        module.RightCensoredLifetime = _RightCensoredLifetime  # type: ignore[attr-defined]

        def failing_fit(family: str, observations: object, /, **options: object) -> object:
            # A FitFailure carries no `converged`; the bridge must record it.
            return SimpleNamespace(
                family=family,
                code="INVALID_SUPPORT",
                observation_count=0,
                event_count=0,
                censored_count=0,
            )

        module.fit = failing_fit  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "veridist", module)

        analysis = run_veridist(
            {"values": [], "censored": [], "null_count": 0, "sampled_rows": 0},
            table_name="t",
            column_name="c",
        )

        assert analysis["fit_succeeded"] is False
        assert analysis["converged"] is False
        assert any("INVALID_SUPPORT" in note for note in analysis["notes"])

    def test_absent_veridist_names_the_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "veridist", None)
        sample = {"values": [1.0], "censored": [False], "null_count": 0, "sampled_rows": 1}
        with pytest.raises(ImportError, match=r"dqt\[bridges\]"):
            run_veridist(sample, table_name="t", column_name="c")


class TestAttachAndBridge:
    def test_attach_writes_under_the_column_key(self) -> None:
        result = PipelineResult(
            run_id="run-001",
            connection_id="conn-a",
            started_at=datetime(2026, 9, 4, tzinfo=UTC),
            ended_at=datetime(2026, 9, 4, tzinfo=UTC),
            status="success",
        )
        analysis = {
            "analyzer": "veridist",
            "schema_name": "main",
            "table_name": "orders",
            "column_name": "amount",
            "family": "lognormal",
        }

        attach_veridist_result(result, analysis)

        assert result.external_analyses["veridist"]["main.orders.amount"] is analysis

    def test_attach_without_a_schema_keys_on_table_and_column(self) -> None:
        result = PipelineResult(
            run_id="run-002",
            connection_id="conn-a",
            started_at=datetime(2026, 9, 4, tzinfo=UTC),
            ended_at=datetime(2026, 9, 4, tzinfo=UTC),
            status="success",
        )
        analysis = {
            "analyzer": "veridist",
            "schema_name": None,
            "table_name": "orders",
            "column_name": "amount",
        }

        attach_veridist_result(result, analysis)

        assert result.external_analyses["veridist"]["orders.amount"] is analysis

    def test_the_bridge_delegates_to_run_veridist(self, fake_veridist: ModuleType) -> None:
        bridge = VeridistBridge()
        sample = {
            "values": [1.0, 2.0],
            "censored": [False, False],
            "null_count": 0,
            "sampled_rows": 2,
        }

        analysis = bridge.fit(sample, table_name="t", column_name="c")

        assert analysis["analyzer"] == "veridist"
        assert bridge.name == "veridist"


def test_dqt_core_never_imports_veridist() -> None:
    """Importing DQT must not pull in the sibling package."""
    module = __import__("dqt.sql.pipeline", fromlist=["*"])

    assert "veridist" not in sys.modules or sys.modules["veridist"] is not None
    assert not hasattr(module, "veridist")
