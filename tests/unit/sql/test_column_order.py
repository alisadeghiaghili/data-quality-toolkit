"""COLUMN_ORDER: intra-row column comparisons (parity task DQT-05).

A table-scoped count rule: ``left_column <op> right_column`` over the
table's rows, e.g. ``start_date <= end_date`` or ``discount <= price``.
The violation predicate is the contract's, exactly::

    (<q_left> IS NOT NULL AND <q_right> IS NOT NULL
     AND NOT (<q_left> <sql_op> <q_right>))

Rows with NULL on either side are NOT violations -- a missing end date is
a completeness problem, not an ordering one. The operator comes from a
closed map (``<``, ``<=``, ``>``, ``>=``, ``==``, ``!=``); the SQL
operator is the map's value, never the raw text, and a column name is
checked against the discovered table, so an injection string is a named
configuration error.

Hand-counted seed (``bookings``, 7 rows)::

    id  start_date  end_date    price  discount  region
    1   2026-01-01  2026-01-05  100    10        north
    2   2026-02-01  2026-01-30  50     5         south   <- start > end
    3   NULL        2026-01-05  70     7         north   <- NULL side: skipped
    4   2026-03-01  NULL        80     8         south   <- NULL side: skipped
    5   2026-04-01  2026-04-01  90     90        north   <- equal dates, equal amounts
    6   2026-04-30  2026-05-01  60     NULL      east    <- discount NULL: skipped
    7   2026-06-01  2026-06-05  30     40        east    <- price < discount

Facts the tests lean on:

- ``start_date <= end_date``: {2} = 1 violation of 7 rows.
- ``start_date < end_date``: {2, 5} = 2 (the tie violates the strict form).
- ``discount <= price``: {7} = 1.
- ``price < discount``: {7} = 1.
- ``price == discount`` (violates when unequal): {1, 2, 3, 4, 7} = 5.
- ``price != discount`` (violates when equal): {5} = 1.
- Filter ``region = 'south'``: population {2, 4}; ``start_date <=
  end_date`` violations {2} = 1 of 2.
"""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleFilter, RuleScope
from dqt.common.storage import RunStore
from dqt.sql.cleansing import (
    CleansingConfig,
    cleanse_apply,
    cleanse_plan,
    quarantine_ddl,
    revert,
)
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema
from tests.counting import CountingConnection

SEED = """
    CREATE TABLE bookings (
        id INTEGER PRIMARY KEY,
        start_date TEXT,
        end_date TEXT,
        price REAL,
        discount REAL,
        region TEXT
    );
    INSERT INTO bookings (id, start_date, end_date, price, discount, region) VALUES
        (1, '2026-01-01', '2026-01-05', 100.0, 10.0, 'north'),
        (2, '2026-02-01', '2026-01-30', 50.0, 5.0, 'south'),
        (3, NULL,         '2026-01-05', 70.0, 7.0, 'north'),
        (4, '2026-03-01', NULL,         80.0, 8.0, 'south'),
        (5, '2026-04-01', '2026-04-01', 90.0, 90.0, 'north'),
        (6, '2026-04-30', '2026-05-01', 60.0, NULL, 'east'),
        (7, '2026-06-01', '2026-06-05', 30.0, 40.0, 'east');
"""


@pytest.fixture
def bookings_db(make_sqlite_db) -> Path:
    """The hand-counted bookings seed, as a SQLite file."""
    return make_sqlite_db("bookings.db", SEED)


@pytest.fixture
def sqlite_dsn(bookings_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{bookings_db}"


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A writable connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///bookings.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(params: dict[str, Any], **kwargs: Any) -> RuleConfig:
    """Build one COLUMN_ORDER rule over the seed table.

    Args:
        params: The rule's params dict (left_column/op/right_column...).
        **kwargs: thresholds / row_filter forwarded to the rule.

    Returns:
        The rule config.

    Example:
        rule = _rule({"left_column": "start_date", "op": "<=", "right_column": "end_date"})
    """
    return RuleConfig(
        name="column_order",
        dimension="consistency",
        severity="error",
        scope=RuleScope(table_pattern="bookings"),
        expression="COLUMN_ORDER",
        params=params,
        **kwargs,
    )


def _apply(sqlite_dsn: str, rule: RuleConfig) -> list[Any]:
    """Run one rule through the full engine and return its issues.

    Args:
        sqlite_dsn: The database DSN.
        rule: The rule to evaluate.

    Returns:
        The issues the engine produced.

    Example:
        issues = _apply(dsn, _rule({...}))
    """
    issues, _ = apply_rules(
        run_id="run-dqt05",
        connection_config=_conn_cfg(sqlite_dsn),
        rules=[rule],
        discovered_tables=discover_schema(_conn_cfg(sqlite_dsn)),
    )
    return issues


DATE_ORDER = {"left_column": "start_date", "op": "<=", "right_column": "end_date"}


class TestColumnOrderVerdicts:
    """The counts, hand-counted from the seed table."""

    @pytest.mark.parametrize(
        ("left", "op", "right", "expected"),
        [
            ("start_date", "<=", "end_date", 1),
            ("start_date", "<", "end_date", 2),
            ("discount", "<=", "price", 1),
            ("price", "<", "discount", 5),  # violates when price >= discount: rows 1-5
            ("price", "==", "discount", 5),
            ("price", "!=", "discount", 1),
        ],
    )
    def test_each_operator_counts_its_violations(
        self, sqlite_dsn: str, left: str, op: str, right: str, expected: int
    ) -> None:
        issues = _apply(sqlite_dsn, _rule({"left_column": left, "op": op, "right_column": right}))

        if expected == 0:
            assert issues == []
            return
        assert len(issues) == 1
        assert "violate" in issues[0].message
        assert issues[0].evidence["breach_count"] == expected
        assert issues[0].evidence["total_rows"] == 7
        assert issues[0].evidence["left_column"] == left
        assert issues[0].evidence["right_column"] == right
        assert issues[0].evidence["op"] == op

    def test_the_zero_violation_path_produces_nothing(self, sqlite_dsn: str) -> None:
        """The decode's zero branch, via a filter that excludes the only
        violator: rows 6 and 7 both satisfy start_date <= end_date."""
        rule = _rule(
            dict(DATE_ORDER),
            filter=RuleFilter(column="region", op="equals", value="east"),
        )
        issues = _apply(sqlite_dsn, rule)

        assert issues == []

    def test_nulls_on_either_side_are_not_violations(self, sqlite_dsn: str) -> None:
        # Rows 3 and 4 carry a NULL on one side; rows 1, 5, 6, 7 are valid.
        # The only violation of start <= end is row 2.
        issues = _apply(sqlite_dsn, _rule(dict(DATE_ORDER)))

        assert len(issues) == 1
        assert issues[0].evidence["breach_count"] == 1

    def test_percent_thresholds_have_a_denominator(self, sqlite_dsn: str) -> None:
        """Unlike CONDITIONAL_NOT_NULL's aggregate, this one projects COUNT(*),
        so percent bounds are real: 1 of 7 rows is ~14%."""
        warned = _apply(
            sqlite_dsn,
            _rule(dict(DATE_ORDER), thresholds={"warn_percent_at": 50}),
        )
        failed = _apply(
            sqlite_dsn,
            _rule(dict(DATE_ORDER), thresholds={"fail_percent_at": 10}),
        )

        assert warned == []
        assert len(failed) == 1
        assert failed[0].severity == "error"
        assert failed[0].evidence["threshold_tier"] == "fail"

    def test_count_thresholds_tier_the_violation_count(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule(dict(DATE_ORDER), thresholds={"warn_at": 1, "fail_at": 5}),
        )

        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_filter_narrows_the_population_first(self, sqlite_dsn: str) -> None:
        rule = _rule(
            dict(DATE_ORDER),
            filter=RuleFilter(column="region", op="equals", value="south"),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].evidence["breach_count"] == 1
        assert issues[0].evidence["total_rows"] == 2

    def test_sample_rows_carry_the_violating_rows(self, sqlite_dsn: str) -> None:
        rule = _rule({**DATE_ORDER, "sample_rows": True})
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        rows = issues[0].evidence["sample_rows"]
        assert [row["id"] for row in rows] == [2]


class TestTheTableIsReadOnce:
    """The grouping invariant: one scan, however many rules share the table."""

    @pytest.fixture
    def run_rules_and_count(
        self, make_sqlite_db: Callable[[str, str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> Callable[[list[RuleConfig]], list[str]]:
        """Evaluate rules with a counting connection; return the statements.

        Args:
            make_sqlite_db: Factory fixture building a SQLite file.
            monkeypatch: Hands the engine a counting connection.

        Returns:
            A callable taking rules and returning the statements seen.

        Example:
            statements = run_rules_and_count([rule])
        """
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        counter = itertools.count()
        real_connect = rules_module.get_connection

        def _run(rules: list[RuleConfig]) -> list[str]:
            db_file = make_sqlite_db(f"bookings{next(counter)}.db", SEED)
            config = ConnectionConfig(id="cost", dsn=f"sqlite:///{db_file}")
            tables = discover_schema(config)
            seen: list[str] = []

            def counting_connect(connection_config: ConnectionConfig) -> Any:
                wrapper = CountingConnection(real_connect(connection_config))
                wrapper.statements = seen
                return wrapper

            monkeypatch.setattr(rules_module, "get_connection", counting_connect)
            apply_rules(
                run_id="run-cost",
                connection_config=config,
                rules=rules,
                discovered_tables=tables,
            )
            return seen

        return _run

    def test_one_rule_costs_one_scan(
        self, run_rules_and_count: Callable[[list[RuleConfig]], list[str]]
    ) -> None:
        statements = run_rules_and_count([_rule(dict(DATE_ORDER))])

        assert len(statements) == 1

    def test_a_sibling_rule_shares_the_scan(
        self, run_rules_and_count: Callable[[list[RuleConfig]], list[str]]
    ) -> None:
        not_null = RuleConfig(
            name="price_present",
            dimension="completeness",
            severity="error",
            scope=RuleScope(table_pattern="bookings", column_pattern="price"),
            expression="NOT NULL",
            params={},
        )
        statements = run_rules_and_count([_rule(dict(DATE_ORDER)), not_null])

        assert len(statements) == 1


class TestColumnOrderValidationRefusesLoudly:
    """Columns are checked against the table; the operator is a closed map."""

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"op": "<=", "right_column": "end_date"},
            {"left_column": "start_date", "op": "<="},
            {"left_column": "start_date", "right_column": "end_date"},
            {"left_column": "start_date", "op": "=>", "right_column": "end_date"},
            {"left_column": "start_date", "op": "=<", "right_column": "end_date"},
            {"left_column": "price", "op": "<", "right_column": "price"},
            {"left_column": "nope", "op": "<", "right_column": "end_date"},
            {
                "left_column": "start_date",
                "op": "id; DROP TABLE bookings; --",
                "right_column": "end_date",
            },
            {
                "left_column": "start_date; DROP TABLE bookings; --",
                "op": "<",
                "right_column": "end_date",
            },
        ],
    )
    def test_invalid_params_produce_an_error_issue(self, sqlite_dsn: str, params: dict) -> None:
        issues = _apply(sqlite_dsn, _rule(params))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "COLUMN_ORDER" in issues[0].message

    def test_the_table_survives_the_injection_attempt(self, sqlite_dsn: str) -> None:
        _apply(
            sqlite_dsn,
            _rule(
                {
                    "left_column": "start_date",
                    "op": "id; DROP TABLE bookings; --",
                    "right_column": "end_date",
                }
            ),
        )
        connection = sqlite3.connect(sqlite_dsn.replace("sqlite:///", ""))
        try:
            rows = connection.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        finally:
            connection.close()

        assert rows == 7

    def test_sentinels_on_column_order_are_refused(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule({**DATE_ORDER, "sentinels": ["N/A"]}),
        )

        assert len(issues) == 1
        assert "only on not null" in issues[0].message.lower()

    def test_quarantine_refuses_a_bad_operator(self, bookings_db: Path) -> None:
        config = ConnectionConfig(id="q", dsn=f"sqlite:///{bookings_db}", read_only=False)
        store = RunStore(db_path=bookings_db.parent / "runs_q5.db")
        store.init_schema()

        with pytest.raises(ValueError):
            cleanse_plan(
                config,
                [
                    CleansingConfig(
                        table_name="bookings",
                        column_name=None,
                        operation="quarantine",
                        params={
                            "rule": {
                                "expression": "COLUMN_ORDER",
                                "left_column": "start_date",
                                "op": "=>",
                                "right_column": "end_date",
                            },
                            "reason": "r",
                        },
                    )
                ],
                store=store,
            )


class TestQuarantineMovesTheCountedSet:
    """The plan/apply/revert triple, with the shared predicate."""

    @pytest.fixture
    def quarantine_env(
        self, make_sqlite_db, tmp_path: Path
    ) -> tuple[ConnectionConfig, RunStore, Path]:
        """Seed, destination and store -- built the way the DBA builds them."""
        database = make_sqlite_db("bookings_q.db", SEED)
        config = ConnectionConfig(id="q", dsn=f"sqlite:///{database}", read_only=False)
        source = next(t for t in discover_schema(config) if t.table_name == "bookings")
        ddl = quarantine_ddl(SqliteDialect(), source, "bookings_quarantined")
        with sqlite3.connect(database) as connection:
            connection.executescript(ddl)
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()
        return config, store, database

    @staticmethod
    def _rows(database: Path, table: str) -> list[tuple[Any, ...]]:
        with sqlite3.connect(database) as connection:
            return [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")]

    def test_plan_apply_revert_round_trip(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="bookings",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {"expression": "COLUMN_ORDER", **DATE_ORDER},
                        "reason": "start_date must not exceed end_date",
                    },
                )
            ],
            store=store,
        )

        assert [entry.row_key["id"] for entry in plan.changes] == [2]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in self._rows(database, "bookings")] == [1, 3, 4, 5, 6, 7]
        assert [row[0] for row in self._rows(database, "bookings_quarantined")] == [2]

        revert(plan.plan_id, config, store=store)

        assert [row[0] for row in self._rows(database, "bookings")] == [1, 2, 3, 4, 5, 6, 7]
        assert self._rows(database, "bookings_quarantined") == []
