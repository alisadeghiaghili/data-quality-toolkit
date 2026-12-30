"""Coded sentinels on NOT NULL rules (parity task DQT-02).

A NULL is the obvious missing value; production tables also carry coded
ones -- ``""``, ``"N/A"``, ``"نامشخص"``, ``-99`` -- that a plain NOT NULL
rule waves through. ``params.sentinels`` lets a NOT NULL rule count those
as violations too, through ONE shared parameterized predicate wired
identically into three places: the grouped count, the bounded sample, and
the quarantine move. The counted set, the sampled set and the moved set
are the same rows by construction -- the property the REFERENCE fragment
established for its own moved-set-equals-counted-set contract.

Hand-counted seed (``customers``, 9 rows)::

    id  status                         amount
    1   'paid'                         100
    2   NULL                           200    <- NULL
    3   'نامشخص'                       300    <- Persian coded sentinel
    4   'N/A'                          400    <- ASCII coded sentinel
    5   ''                             500    <- empty string
    6   "'; DROP TABLE customers; --"  600    <- injection string as data
    7   'active'                       700
    8   'paid'                         -99    <- numeric sentinel value
    9   'paid'                         -999   <- numeric sentinel value

Facts the tests lean on:

- plain NOT NULL on ``status``: 1 violation (id 2);
- sentinels ``["", "N/A", "نامشخص"]``: violations {2, 3, 4, 5} = 4;
- sentinels ``["نامشخص"]``: {2, 3} = 2;
- sentinels ``[""]``: {2, 5} = 2;
- the injection string as a sentinel: {2, 6} = 2, and the table survives
  -- the value is a bound parameter, never SQL text;
- numeric sentinels ``[-99, -999]`` on ``amount``: {8, 9} = 2;
- filter ``id > 4`` plus sentinels ``["", "N/A", "نامشخص"]``: population
  {5..9} = 5 rows, violations {5} = 1.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import (
    ConnectionConfig,
    RuleConfig,
    RuleFilter,
    RuleScope,
    RuleThresholds,
)
from dqt.common.storage import RunStore
from dqt.sql._coded_missing import checked_sentinels
from dqt.sql.cleansing import (
    CleansingConfig,
    cleanse_apply,
    cleanse_plan,
    quarantine_ddl,
    revert,
)
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.rules import _fragment_not_null, apply_rules
from dqt.sql.schema_discovery import discover_schema
from tests.eval_helpers import eval_not_null

#: The injection string, used as a sentinel value AND as seeded data. A
#: predicate that interpolates it would drop the table; a predicate that
#: binds it counts the row and leaves the schema alone.
INJECTION = "'; DROP TABLE customers; --"

SEED = """
    CREATE TABLE customers (
        id INTEGER PRIMARY KEY,
        status TEXT,
        amount INTEGER
    );
    INSERT INTO customers (id, status, amount) VALUES
        (1, 'paid',          100),
        (2, NULL,            200),
        (3, 'نامشخص',        300),
        (4, 'N/A',           400),
        (5, '',              500),
        (6, '''; DROP TABLE customers; --', 600),
        (7, 'active',        700),
        (8, 'paid',          -99),
        (9, 'paid',          -999);
"""

PERSIAN_SENTINEL = "نامشخص"
STRING_SENTINELS = ["", "N/A", PERSIAN_SENTINEL]


@pytest.fixture
def customers_db(make_sqlite_db) -> Path:
    """The hand-counted customers seed, as a SQLite file."""
    return make_sqlite_db("customers.db", SEED)


@pytest.fixture
def sqlite_dsn(customers_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{customers_db}"


@pytest.fixture
def sqlite_dialect() -> SqliteDialect:
    """The dialect the count tests run under."""
    return SqliteDialect()


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A writable connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///customers.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(
    params: dict[str, Any],
    *,
    expression: str = "NOT NULL",
    column_pattern: str = "status",
    thresholds: RuleThresholds | None = None,
    row_filter: RuleFilter | None = None,
    scope: RuleScope | None = None,
) -> RuleConfig:
    """Build one rule config for the sentinel tests.

    Args:
        params: The rule's params dict (sentinels, sample_rows, bounds...).
        expression: The rule expression under test.
        column_pattern: Scope glob for the checked column.
        thresholds: Optional two-tier ladder.
        row_filter: Optional row-subset filter.
        scope: Optional explicit scope (table-level tests use table_pattern).

    Returns:
        The rule config.

    Example:
        rule = _rule({"sentinels": ["N/A"]})
    """
    return RuleConfig(
        name="sentinel_rule",
        dimension="completeness",
        severity="error",
        scope=scope or RuleScope(column_pattern=column_pattern),
        expression=expression,
        params=params,
        thresholds=thresholds,
        filter=row_filter,
    )


def _eval_counts(
    customers_db: Path,
    dialect: SqliteDialect,
    column: str,
    sentinels: tuple[Any, ...] = (),
) -> tuple[int, int]:
    """Run the NOT NULL fragment's aggregates over the seed.

    Args:
        customers_db: The seeded SQLite file.
        dialect: The dialect to evaluate under.
        column: The column to check.
        sentinels: Coded-missing values to count as violations.

    Returns:
        ``(total_rows, missing_count)``.

    Example:
        total, missing = _eval_counts(db, dialect, "status", ("N/A",))
    """
    connection = sqlite3.connect(str(customers_db))
    try:
        values = eval_not_null(
            connection.cursor(), None, "customers", column, dialect, sentinels=sentinels
        )
    finally:
        connection.close()
    return values


def _apply(sqlite_dsn: str, rule: RuleConfig) -> list[Any]:
    """Run one rule through the full engine and return its issues.

    Args:
        sqlite_dsn: The database DSN.
        rule: The rule to evaluate.

    Returns:
        The issues the engine produced.

    Example:
        issues = _apply(dsn, _rule({"sentinels": ["N/A"]}))
    """
    issues, _ = apply_rules(
        run_id="run-sentinel",
        connection_config=_conn_cfg(sqlite_dsn),
        rules=[rule],
        discovered_tables=discover_schema(_conn_cfg(sqlite_dsn)),
    )
    return issues


class TestTheUnchangedPathStaysByteIdentical:
    """Without sentinels the SQL must not move a single byte.

    The contract is "100% unchanged": a rule written before this feature
    compiles to the same aggregates, the same message and the same
    evidence keys it always did.
    """

    def test_fragment_without_sentinels_is_the_legacy_sql(self, sqlite_dialect) -> None:
        expressions, binds = _fragment_not_null('"status"', (), sqlite_dialect)

        assert expressions == ("COUNT(*)", 'COUNT(*) - COUNT("status")')
        assert binds == ()

    def test_eval_without_sentinels_counts_only_nulls(
        self, customers_db: Path, sqlite_dialect: SqliteDialect
    ) -> None:
        total, missing = _eval_counts(customers_db, sqlite_dialect, "status")

        assert (total, missing) == (9, 1)


class TestSentinelCountsAreHandCounted:
    """The fragment's arithmetic, counted by hand from the seed table."""

    def test_persian_sentinel_counts_with_nulls(
        self, customers_db: Path, sqlite_dialect: SqliteDialect
    ) -> None:
        total, missing = _eval_counts(customers_db, sqlite_dialect, "status", (PERSIAN_SENTINEL,))

        assert (total, missing) == (9, 2)

    def test_empty_and_ascii_sentinels_count_together(
        self, customers_db: Path, sqlite_dialect: SqliteDialect
    ) -> None:
        total, missing = _eval_counts(customers_db, sqlite_dialect, "status", ("", "N/A"))

        assert (total, missing) == (9, 3)

    def test_numeric_sentinels_count_on_an_integer_column(
        self, customers_db: Path, sqlite_dialect: SqliteDialect
    ) -> None:
        total, missing = _eval_counts(customers_db, sqlite_dialect, "amount", (-99, -999))

        assert (total, missing) == (9, 2)

    def test_sentinel_values_are_bound_not_interpolated(self, sqlite_dialect) -> None:
        expressions, binds = _fragment_not_null('"status"', (INJECTION,), sqlite_dialect)

        assert INJECTION not in " ".join(expressions)
        assert binds == (INJECTION,)

    def test_injection_sentinel_counts_its_row_and_breaks_nothing(
        self, customers_db: Path, sqlite_dialect: SqliteDialect
    ) -> None:
        total, missing = _eval_counts(customers_db, sqlite_dialect, "status", (INJECTION,))

        assert (total, missing) == (9, 2)
        connection = sqlite3.connect(str(customers_db))
        try:
            survivors = connection.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        finally:
            connection.close()
        assert survivors == 9


class TestApplyRulesCarriesSentinelsThrough:
    """The full engine: issues, evidence, thresholds, filters, samples."""

    def test_issue_counts_nulls_and_sentinels(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule({"sentinels": STRING_SENTINELS}))

        assert len(issues) == 1
        assert "has 4 missing value(s)" in issues[0].message
        assert issues[0].evidence["missing_count"] == 4
        assert issues[0].evidence["total_rows"] == 9

    def test_plain_rule_message_and_evidence_unchanged(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule({}))

        assert len(issues) == 1
        assert "NULL value(s)" in issues[0].message
        assert issues[0].evidence["null_count"] == 1
        assert "missing_count" not in issues[0].evidence

    def test_thresholds_tier_the_sentinel_count(self, sqlite_dsn: str) -> None:
        rule = _rule(
            {"sentinels": STRING_SENTINELS},
            thresholds=RuleThresholds(warn_at=3, fail_at=5),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_filter_narrows_the_population_first(self, sqlite_dsn: str) -> None:
        rule = _rule(
            {"sentinels": STRING_SENTINELS},
            row_filter=RuleFilter(column="id", op="greater_than", value=4),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].evidence["missing_count"] == 1
        assert issues[0].evidence["total_rows"] == 5

    def test_sample_rows_carry_the_violating_rows(self, sqlite_dsn: str) -> None:
        rule = _rule({"sentinels": STRING_SENTINELS, "sample_rows": True})
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        rows = issues[0].evidence["sample_rows"]
        assert sorted(row["id"] for row in rows) == [2, 3, 4, 5]
        assert any(row["status"] == PERSIAN_SENTINEL for row in rows)

    def test_sentinels_on_another_expression_is_refused_by_name(self, sqlite_dsn: str) -> None:
        rule = _rule({"sentinels": ["N/A"], "min": 0}, expression="RANGE", column_pattern="amount")
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "only on not null" in issues[0].message.lower()

    def test_sentinels_on_a_table_expression_is_refused_by_name(self, sqlite_dsn: str) -> None:
        rule = _rule(
            {"sentinels": ["N/A"]},
            expression="FRESHNESS",
            scope=RuleScope(table_pattern="customers"),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "only on not null" in issues[0].message.lower()


class TestSentinelValidationRefusesLoudly:
    """Every malformed sentinel list is refused, by name, before any query.

    The engine's contract for a rule it cannot compile: an error-severity
    issue naming the rule and the refusal -- a misconfigured rule reports
    itself loudly instead of passing quietly, the NEW-Q pattern. The
    validator underneath raises the contract's "loud ValueError" directly;
    the last test in this class pins that layer too.
    """

    @pytest.mark.parametrize(
        "bad",
        [
            [],
            (),
            ["N/A", -99],
            [True],
            [1, True],
            ["N/A", None],
            [float("nan")],
            [float("inf")],
            ["N/A"] * 65,
            "N/A",
            {"N/A"},
            [["N/A"]],
            {"a": 1},
        ],
    )
    def test_invalid_sentinels_are_refused(self, sqlite_dsn: str, bad: Any) -> None:
        issues = _apply(sqlite_dsn, _rule({"sentinels": bad}))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "params.sentinels" in issues[0].message

    def test_exactly_64_sentinels_are_accepted(self, sqlite_dsn: str) -> None:
        rule = _rule({"sentinels": [f"missing-{index}" for index in range(64)]})
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].evidence["missing_count"] == 1

    def test_the_validator_itself_raises_value_error(self) -> None:
        """The contract's word, at the layer that owns it: a loud ValueError."""
        with pytest.raises(ValueError):
            checked_sentinels(["N/A", -99])


class TestQuarantineMovesTheCountedSet:
    """The plan/apply/revert triple, with sentinels, end to end.

    The moved set is the counted set by construction: one shared predicate,
    asked in three places.
    """

    @pytest.fixture
    def quarantine_env(
        self, make_sqlite_db, tmp_path: Path
    ) -> tuple[ConnectionConfig, RunStore, Path]:
        """Seed, destination and store -- built the way the DBA builds them."""
        database = make_sqlite_db("customers_q.db", SEED)
        config = ConnectionConfig(id="q", dsn=f"sqlite:///{database}", read_only=False)
        source = next(t for t in discover_schema(config) if t.table_name == "customers")
        ddl = quarantine_ddl(SqliteDialect(), source, "customers_quarantined")
        with sqlite3.connect(database) as connection:
            connection.executescript(ddl)
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()
        return config, store, database

    @staticmethod
    def _config(sentinels: list[str] | None = None) -> CleansingConfig:
        rule: dict[str, Any] = {"expression": "NOT NULL", "column": "status"}
        if sentinels is not None:
            rule["sentinels"] = sentinels
        return CleansingConfig(
            table_name="customers",
            column_name=None,
            operation="quarantine",
            params={"rule": rule, "reason": "status must be present"},
        )

    @staticmethod
    def _rows(database: Path, table: str) -> list[tuple[Any, ...]]:
        with sqlite3.connect(database) as connection:
            return [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")]

    def test_plan_moves_nulls_and_sentinels_together(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, _ = quarantine_env
        plan = cleanse_plan(config, [self._config(STRING_SENTINELS)], store=store)

        assert [entry.row_key["id"] for entry in plan.changes] == [2, 3, 4, 5]

    def test_apply_and_revert_round_trip(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(config, [self._config(STRING_SENTINELS)], store=store)
        cleanse_apply(plan.plan_id, config, store=store)

        assert [row[0] for row in self._rows(database, "customers")] == [1, 6, 7, 8, 9]
        assert [row[0] for row in self._rows(database, "customers_quarantined")] == [2, 3, 4, 5]

        revert(plan.plan_id, config, store=store)

        assert [row[0] for row in self._rows(database, "customers")] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
        assert self._rows(database, "customers_quarantined") == []
        assert any(row[1] == PERSIAN_SENTINEL for row in self._rows(database, "customers"))

    def test_plain_rule_moves_only_the_null(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, _ = quarantine_env
        plan = cleanse_plan(config, [self._config()], store=store)

        assert [entry.row_key["id"] for entry in plan.changes] == [2]

    def test_invalid_sentinels_refuse_at_plan_time(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, _ = quarantine_env

        with pytest.raises(ValueError):
            cleanse_plan(config, [self._config(["N/A", -99])], store=store)
