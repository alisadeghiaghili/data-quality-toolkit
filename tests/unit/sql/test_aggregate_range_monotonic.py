"""AGGREGATE_RANGE and MONOTONIC (parity task DQT-04).

Two column-scoped verdicts the closed set did not have: a rule over a
column's *aggregate* (AVG/SUM/MIN/MAX within bounds), and a rule over a
column's *order* (monotonicity relative to another column). Both are
set-based and single-scan: the aggregate rides one query, the order rides
one ``LAG`` window over a derived table.

Hand-counted seed (``metrics_daily``, 8 rows)::

    id  placed_at     amount
    1   2026-01-01    10.0
    2   2026-01-02    20.0
    3   2026-01-03    30.0
    4   2026-01-04    30.0   <- tie with id 3
    5   2026-01-05    20.0   <- dip
    6   2026-01-06    40.0
    7   2026-01-07    NULL   <- skipped cleanly
    8   2026-01-08    60.0   <- previous is NULL: skipped

Facts the tests lean on (amount, non-NULL values 10,20,30,30,20,40,60):

- SUM = 210, AVG = 30.0, MIN = 10, MAX = 60; total rows = 8.
- MONOTONIC amount increasing (order by id): {5} = 1 violation.
- MONOTONIC amount strictly_increasing: {4, 5} = 2 (the tie violates).
- MONOTONIC amount decreasing: {2, 3, 6} = 3.
- MONOTONIC amount strictly_decreasing: {2, 3, 4, 6} = 4.
- MONOTONIC placed_at increasing / strictly_increasing: 0 (dates ascend).
- The NULL row (7) and the row after it (8) are skipped cleanly: neither
  creates a violation nor masks one that is not there.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dqt.common.models import ConnectionConfig, RuleConfig, RuleFilter, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SEED = """
    CREATE TABLE metrics_daily (
        id INTEGER PRIMARY KEY,
        placed_at TEXT,
        amount REAL
    );
    INSERT INTO metrics_daily (id, placed_at, amount) VALUES
        (1, '2026-01-01', 10.0),
        (2, '2026-01-02', 20.0),
        (3, '2026-01-03', 30.0),
        (4, '2026-01-04', 30.0),
        (5, '2026-01-05', 20.0),
        (6, '2026-01-06', 40.0),
        (7, '2026-01-07', NULL),
        (8, '2026-01-08', 60.0);

    CREATE TABLE metrics_empty (id INTEGER PRIMARY KEY, amount REAL);

    CREATE TABLE metrics_all_null (id INTEGER PRIMARY KEY, amount REAL);
    INSERT INTO metrics_all_null (id, amount) VALUES (1, NULL), (2, NULL);
"""


@pytest.fixture
def metrics_db(make_sqlite_db) -> Path:
    """The hand-counted seed, as a SQLite file."""
    return make_sqlite_db("metrics.db", SEED)


@pytest.fixture
def sqlite_dsn(metrics_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{metrics_db}"


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A writable connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///metrics.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    column: str = "amount",
    table: str = "metrics_daily",
    thresholds: dict[str, Any] | None = None,
    row_filter: RuleFilter | None = None,
) -> RuleConfig:
    """Build one rule over the seed tables.

    Args:
        expression: The rule expression.
        params: The rule's params dict.
        column: The checked column.
        table: The target table pattern.
        thresholds: Optional ladder, as a dict.
        row_filter: Optional row-subset filter.

    Returns:
        The rule config.

    Example:
        rule = _rule("MONOTONIC", {"order_by": "id", "direction": "increasing"})
    """
    return RuleConfig(
        name=f"{expression.lower()}_{column}_{table}",
        dimension="validity",
        severity="error",
        scope=RuleScope(table_pattern=table, column_pattern=column),
        expression=expression,
        params=params,
        thresholds=thresholds,
        filter=row_filter,
    )


def _apply(sqlite_dsn: str, rule: RuleConfig) -> list[Any]:
    """Run one rule through the full engine and return its issues.

    Args:
        sqlite_dsn: The database DSN.
        rule: The rule to evaluate.

    Returns:
        The issues the engine produced.

    Example:
        issues = _apply(dsn, _rule("MONOTONIC", {...}))
    """
    issues, _ = apply_rules(
        run_id="run-dqt04",
        connection_config=_conn_cfg(sqlite_dsn),
        rules=[rule],
        discovered_tables=discover_schema(_conn_cfg(sqlite_dsn)),
    )
    return issues


class TestAggregateRangeVerdicts:
    """The aggregate verdict, hand-counted from the seed."""

    def test_an_aggregate_inside_the_bounds_passes(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 25, "max": 35}))

        assert issues == []

    def test_an_aggregate_below_the_min_is_a_finding(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 35, "max": 45}))

        assert len(issues) == 1
        assert "outside" in issues[0].message
        assert issues[0].evidence["func"] == "AVG"
        assert issues[0].evidence["aggregate_value"] == 30.0
        assert issues[0].evidence["total_rows"] == 8

    def test_an_aggregate_above_the_max_is_a_finding(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "SUM", "min": 0, "max": 100}))

        assert len(issues) == 1
        assert issues[0].evidence["aggregate_value"] == 210.0

    def test_a_single_bound_judges_one_side(self, sqlite_dsn: str) -> None:
        too_high = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "MAX", "min": 100}))
        too_low = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "MIN", "max": 5}))

        assert len(too_high) == 1
        assert len(too_low) == 1

    def test_the_func_is_accepted_case_insensitively(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "avg", "min": 35}))

        assert len(issues) == 1
        assert issues[0].evidence["func"] == "AVG"

    def test_an_empty_table_is_a_named_finding_not_a_silent_pass(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 0}, table="metrics_empty"),
        )

        assert len(issues) == 1
        assert "returned no value" in issues[0].message
        assert issues[0].evidence["aggregate_value"] is None

    def test_an_all_null_column_is_a_named_finding(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule("AGGREGATE_RANGE", {"func": "SUM", "min": 0}, table="metrics_all_null"),
        )

        assert len(issues) == 1
        assert "returned no value" in issues[0].message

    def test_the_evidence_is_json_safe(self, sqlite_dsn: str) -> None:
        """DECIMAL aggregates arrive as Decimal on some engines; the evidence
        must survive json.dumps either way (the NEW-AF lesson)."""
        issues = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 35}))

        dumped = json.dumps(issues[0].evidence, default=str)
        assert "aggregate_value" in dumped


class TestAggregateRangeValidationRefusesLoudly:
    """Bad parameters are error issues naming the refusal, before any query."""

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"func": "MEDIAN", "min": 0},
            {"func": 5, "min": 0},
            {"func": "AVG"},
            {"func": "AVG", "min": 10, "max": 5},
        ],
    )
    def test_invalid_params_produce_an_error_issue(self, sqlite_dsn: str, params: dict) -> None:
        issues = _apply(sqlite_dsn, _rule("AGGREGATE_RANGE", params))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "AGGREGATE_RANGE" in issues[0].message

    @pytest.mark.parametrize("bad_bound", [True, "0"])
    def test_the_config_layer_refuses_non_numeric_bounds_before_anything_else(
        self, bad_bound: Any
    ) -> None:
        """RuleConfig's params validator is the first line: a bool or a
        string bound never reaches the engine. (The same first line DQT-03
        pinned for STRING_LENGTH -- it guards every rule's min/max.)"""
        with pytest.raises(ValidationError):
            RuleConfig(
                name="ar_bad_bound",
                dimension="validity",
                severity="error",
                scope=RuleScope(table_pattern="metrics_daily", column_pattern="amount"),
                expression="AGGREGATE_RANGE",
                params={"func": "AVG", "min": bad_bound},
            )

    def test_an_average_over_text_is_refused_by_the_type_gate(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 0}, column="placed_at"),
        )

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "not meaningful" in issues[0].message

    def test_thresholds_are_refused_by_name(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule(
                "AGGREGATE_RANGE",
                {"func": "AVG", "min": 0},
                thresholds={"warn_at": 1},
            ),
        )

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "does not take thresholds" in issues[0].message

    def test_the_other_knobs_are_refused_by_name(self, sqlite_dsn: str) -> None:
        filtered = _apply(
            sqlite_dsn,
            _rule(
                "AGGREGATE_RANGE",
                {"func": "AVG", "min": 0},
                row_filter=RuleFilter(column="id", op="is_not_null"),
            ),
        )
        sampled = _apply(
            sqlite_dsn,
            _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 0, "sample_rows": True}),
        )
        sentinelled = _apply(
            sqlite_dsn,
            _rule("AGGREGATE_RANGE", {"func": "AVG", "min": 0, "sentinels": ["N/A"]}),
        )

        assert filtered[0].severity == "error"
        assert sampled[0].severity == "error"
        assert "only on not null" in sentinelled[0].message.lower()

    def test_quarantine_refuses_aggregate_range(self, metrics_db: Path) -> None:
        from dqt.sql.cleansing import CleansingConfig, cleanse_plan  # noqa: PLC0415

        config = ConnectionConfig(id="q", dsn=f"sqlite:///{metrics_db}", read_only=False)
        from dqt.common.storage import RunStore  # noqa: PLC0415

        store = RunStore(db_path=metrics_db.parent / "runs_q4.db")
        store.init_schema()
        with pytest.raises(ValueError, match="AGGREGATE_RANGE"):
            cleanse_plan(
                config,
                [
                    CleansingConfig(
                        table_name="metrics_daily",
                        column_name=None,
                        operation="quarantine",
                        params={
                            "rule": {"expression": "AGGREGATE_RANGE", "column": "amount"},
                            "reason": "r",
                        },
                    )
                ],
                store=store,
            )


class TestMonotonicVerdicts:
    """The order verdicts, hand-counted from the seed."""

    @pytest.mark.parametrize(
        ("direction", "expected"),
        [
            ("increasing", 1),
            ("strictly_increasing", 2),
            ("decreasing", 3),
            ("strictly_decreasing", 4),
        ],
    )
    def test_each_direction_counts_its_violations(
        self, sqlite_dsn: str, direction: str, expected: int
    ) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule("MONOTONIC", {"order_by": "id", "direction": direction}),
        )

        if expected == 0:
            assert issues == []
            return
        assert len(issues) == 1
        assert "out-of-order" in issues[0].message
        assert issues[0].evidence["monotonic_violation_count"] == expected
        assert issues[0].evidence["total_rows"] == 8
        assert issues[0].evidence["order_by"] == "id"
        assert issues[0].evidence["direction"] == direction

    def test_ascending_dates_pass_both_directions(self, sqlite_dsn: str) -> None:
        for direction in ("increasing", "strictly_increasing"):
            issues = _apply(
                sqlite_dsn,
                _rule("MONOTONIC", {"order_by": "id", "direction": direction}, column="placed_at"),
            )
            assert issues == [], direction

    def test_thresholds_tier_the_violation_count(self, sqlite_dsn: str) -> None:
        warned = _apply(
            sqlite_dsn,
            _rule(
                "MONOTONIC",
                {"order_by": "id", "direction": "increasing"},
                thresholds={"warn_at": 1},
            ),
        )
        silent = _apply(
            sqlite_dsn,
            _rule(
                "MONOTONIC",
                {"order_by": "id", "direction": "increasing"},
                thresholds={"warn_at": 2},
            ),
        )

        assert len(warned) == 1
        assert warned[0].severity == "warning"
        assert warned[0].evidence["threshold_tier"] == "warn"
        assert silent == []

    def test_the_filter_and_sample_knobs_are_refused_by_name(self, sqlite_dsn: str) -> None:
        filtered = _apply(
            sqlite_dsn,
            _rule(
                "MONOTONIC",
                {"order_by": "id", "direction": "increasing"},
                row_filter=RuleFilter(column="id", op="is_not_null"),
            ),
        )
        sampled = _apply(
            sqlite_dsn,
            _rule(
                "MONOTONIC",
                {"order_by": "id", "direction": "increasing", "sample_rows": True},
            ),
        )

        assert filtered[0].severity == "error"
        assert sampled[0].severity == "error"

    def test_quarantine_refuses_monotonic_by_name(self, metrics_db: Path) -> None:
        from dqt.common.storage import RunStore  # noqa: PLC0415
        from dqt.sql.cleansing import (  # noqa: PLC0415
            CleansingConfig,
            cleanse_plan,
        )

        config = ConnectionConfig(id="q", dsn=f"sqlite:///{metrics_db}", read_only=False)
        store = RunStore(db_path=metrics_db.parent / "runs_q4b.db")
        store.init_schema()
        with pytest.raises(ValueError, match="MONOTONIC"):
            cleanse_plan(
                config,
                [
                    CleansingConfig(
                        table_name="metrics_daily",
                        column_name=None,
                        operation="quarantine",
                        params={
                            "rule": {
                                "expression": "MONOTONIC",
                                "column": "amount",
                                "order_by": "id",
                                "direction": "increasing",
                            },
                            "reason": "r",
                        },
                    )
                ],
                store=store,
            )


class TestMonotonicValidationRefusesLoudly:
    """order_by is checked against the discovered columns; direction is a
    closed set. An injection string is not a column, and says so."""

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"order_by": "id"},
            {"direction": "increasing"},
            {"order_by": "nope", "direction": "increasing"},
            {"order_by": "id; DROP TABLE metrics_daily; --", "direction": "increasing"},
            {"order_by": "id", "direction": "upward"},
            {"order_by": "id", "direction": 5},
        ],
    )
    def test_invalid_params_produce_an_error_issue(self, sqlite_dsn: str, params: dict) -> None:
        issues = _apply(sqlite_dsn, _rule("MONOTONIC", params))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "MONOTONIC" in issues[0].message

    def test_the_table_survives_the_injection_attempt(self, sqlite_dsn: str) -> None:
        _apply(
            sqlite_dsn,
            _rule(
                "MONOTONIC",
                {"order_by": "id; DROP TABLE metrics_daily; --", "direction": "increasing"},
            ),
        )
        connection = sqlite3.connect(sqlite_dsn.replace("sqlite:///", ""))
        try:
            rows = connection.execute("SELECT COUNT(*) FROM metrics_daily").fetchone()[0]
        finally:
            connection.close()

        assert rows == 8
