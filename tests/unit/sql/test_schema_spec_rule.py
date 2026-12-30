"""SCHEMA_SPEC: the zero-query spec comparison (parity task DQT-07).

A table-scoped rule comparing the discovered column metadata against
``params.expected_columns`` — ``{col: {"type"?: str, "nullable"?: bool}}``
plus ``allow_extra_columns`` — with **zero SQL queries**: the verdict is
computed from the discovery pass the run already paid for, exactly the
way SCHEMA_MATCH answers without touching the data.

The type comparison follows SCHEMA_MATCH's settled semantics: the leading
type token (``VARCHAR(50)`` matches ``VARCHAR(100)``), because lengths and
precisions differ between environments without meaning a different column.

Hand-counted seed (``orders``): columns ``id`` (INTEGER, not nullable —
the primary key), ``email`` (TEXT, nullable), ``amount`` (REAL, nullable).
"""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema
from tests.counting import CountingConnection

SEED = """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        email TEXT,
        amount REAL
    );
    INSERT INTO orders (id, email, amount) VALUES (1, 'a@x.com', 10.0);
"""

CLEAN_SPEC: dict[str, Any] = {
    "id": {"type": "INTEGER"},
    "email": {"type": "TEXT", "nullable": True},
    "amount": {"type": "REAL", "nullable": True},
}


@pytest.fixture
def orders_db(make_sqlite_db) -> Path:
    """The hand-counted orders seed, as a SQLite file."""
    return make_sqlite_db("orders_spec.db", SEED)


@pytest.fixture
def sqlite_dsn(orders_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{orders_db}"


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A writable connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///orders.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(params: dict[str, Any], thresholds: dict[str, Any] | None = None) -> RuleConfig:
    """Build one SCHEMA_SPEC rule over the seed table.

    Args:
        params: The rule's params dict.
        thresholds: Optional ladder (refused by the expression, but the
            refusal must be by name).

    Returns:
        The rule config.

    Example:
        rule = _rule({"expected_columns": CLEAN_SPEC})
    """
    return RuleConfig(
        name="schema_spec_orders",
        dimension="consistency",
        severity="error",
        scope=RuleScope(table_pattern="orders"),
        expression="SCHEMA_SPEC",
        params=params,
        thresholds=thresholds,
    )


def _apply(sqlite_dsn: str, rule: RuleConfig) -> list[Any]:
    """Run one rule through the full engine and return its issues.

    Args:
        sqlite_dsn: The database DSN.
        rule: The rule to evaluate.

    Returns:
        The issues the engine produced.

    Example:
        issues = _apply(dsn, _rule({"expected_columns": {...}}))
    """
    issues, _ = apply_rules(
        run_id="run-dqt07",
        connection_config=_conn_cfg(sqlite_dsn),
        rules=[rule],
        discovered_tables=discover_schema(_conn_cfg(sqlite_dsn)),
    )
    return issues


class TestSchemaSpecVerdicts:
    """The spec comparison, hand-counted from the seed."""

    def test_a_matching_spec_passes(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule({"expected_columns": CLEAN_SPEC}))

        assert issues == []

    def test_an_extra_column_is_a_violation_by_default(self, sqlite_dsn: str) -> None:
        spec = {name: spec for name, spec in CLEAN_SPEC.items() if name != "amount"}
        issues = _apply(sqlite_dsn, _rule({"expected_columns": spec}))

        assert len(issues) == 1
        assert "extra" in issues[0].message
        assert issues[0].evidence["extra_columns"] == ["amount"]
        assert issues[0].evidence["extra_count"] == 1

    def test_allow_extra_columns_makes_extras_clean(self, sqlite_dsn: str) -> None:
        spec = {name: spec for name, spec in CLEAN_SPEC.items() if name != "amount"}
        issues = _apply(
            sqlite_dsn,
            _rule({"expected_columns": spec, "allow_extra_columns": True}),
        )

        assert issues == []

    def test_a_missing_column_is_a_violation(self, sqlite_dsn: str) -> None:
        spec = {**CLEAN_SPEC, "ghost": {"type": "TEXT"}}
        issues = _apply(sqlite_dsn, _rule({"expected_columns": spec}))

        assert len(issues) == 1
        assert issues[0].evidence["missing_columns"] == ["ghost"]
        assert issues[0].evidence["missing_count"] == 1

    def test_a_type_mismatch_is_a_violation(self, sqlite_dsn: str) -> None:
        spec = {**CLEAN_SPEC, "id": {"type": "VARCHAR"}}
        issues = _apply(sqlite_dsn, _rule({"expected_columns": spec}))

        assert len(issues) == 1
        assert issues[0].evidence["type_mismatch_count"] == 1
        mismatch = issues[0].evidence["type_mismatches"][0]
        assert mismatch["column"] == "id"
        assert mismatch["expected_type"] == "VARCHAR"
        assert mismatch["actual_type"] == "INTEGER"

    def test_type_lengths_do_not_matter(self, sqlite_dsn: str) -> None:
        """SCHEMA_MATCH's settled semantics: the leading token compares."""
        spec = {**CLEAN_SPEC, "email": {"type": "TEXT(255)"}}
        issues = _apply(sqlite_dsn, _rule({"expected_columns": spec}))

        assert issues == []

    def test_a_nullable_mismatch_is_a_violation(self, sqlite_dsn: str) -> None:
        spec = {**CLEAN_SPEC, "email": {"type": "TEXT", "nullable": False}}
        issues = _apply(sqlite_dsn, _rule({"expected_columns": spec}))

        assert len(issues) == 1
        assert issues[0].evidence["nullable_mismatch_count"] == 1
        mismatch = issues[0].evidence["nullable_mismatches"][0]
        assert mismatch["column"] == "email"
        assert mismatch["expected_nullable"] is False
        assert mismatch["actual_nullable"] is True

    def test_every_difference_class_reports_at_once(self, sqlite_dsn: str) -> None:
        spec = {"id": {"type": "VARCHAR"}, "ghost": {"type": "TEXT"}}
        issues = _apply(sqlite_dsn, _rule({"expected_columns": spec}))

        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["missing_columns"] == ["ghost"]
        assert sorted(evidence["extra_columns"]) == ["amount", "email"]
        assert evidence["type_mismatch_count"] == 1


class TestSchemaSpecRunsNoQuery:
    """The zero-query contract, proven with a counting connection."""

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
            db_file = make_sqlite_db(f"orders{next(counter)}.db", SEED)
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

    def test_a_matching_spec_costs_no_query(
        self, run_rules_and_count: Callable[[list[RuleConfig]], list[str]]
    ) -> None:
        statements = run_rules_and_count([_rule({"expected_columns": CLEAN_SPEC})])

        assert statements == []

    def test_a_violating_spec_costs_no_query(
        self, run_rules_and_count: Callable[[list[RuleConfig]], list[str]]
    ) -> None:
        """The verdict is computed at compile time, from metadata the run
        already paid for — even a diffing verdict runs nothing."""
        statements = run_rules_and_count([_rule({"expected_columns": {"ghost": {"type": "TEXT"}}})])

        assert statements == []


class TestSchemaSpecValidationRefusesLoudly:
    """Bad specs are error issues naming the refusal, before any verdict."""

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"expected_columns": []},
            {"expected_columns": {"id": "INTEGER"}},
            {"expected_columns": {"id": {"typeul": "INTEGER"}}},
            {"expected_columns": {"id": {"nullable": "yes"}}},
            {"expected_columns": CLEAN_SPEC, "allow_extra_columns": "yes"},
            {"expected_columns": {}},
        ],
    )
    def test_invalid_params_produce_an_error_issue(self, sqlite_dsn: str, params: dict) -> None:
        issues = _apply(sqlite_dsn, _rule(params))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "SCHEMA_SPEC" in issues[0].message

    def test_thresholds_are_refused_by_name(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule({"expected_columns": CLEAN_SPEC}, thresholds={"warn_at": 1}),
        )

        assert len(issues) == 1
        assert "does not take thresholds" in issues[0].message

    def test_sentinels_on_schema_spec_are_refused(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule({"expected_columns": CLEAN_SPEC, "sentinels": ["N/A"]}),
        )

        assert len(issues) == 1
        assert "only on not null" in issues[0].message.lower()

    def test_the_seed_table_survives(self, orders_db: Path) -> None:
        connection = sqlite3.connect(str(orders_db))
        try:
            rows = connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        finally:
            connection.close()

        assert rows == 1
