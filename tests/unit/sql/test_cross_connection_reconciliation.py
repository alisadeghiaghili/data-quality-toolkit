"""Cross-connection reconciliation and grouped/filtered matching (DQT-09).

``ROW_COUNT_MATCH`` / ``AGGREGATE_MATCH`` gain three things here:

* ``params.source_filter`` / ``params.reference_filter`` — a ``RuleFilter``-
  shaped dict narrowing each side through the closed operator set (zero raw
  SQL), and ``group_by`` segmenting the reconciliation per group;
* ``params.reference_connection`` — the reference side lives on a named
  secondary connection (``DQPipelineConfig.reference_connections``), opened
  read-only, so two databases on two engines can be reconciled;
* the comparison happens in Python on ``Decimal`` values, never float
  arithmetic on the sums, with the group cardinality capped so memory stays
  flat.

The contract's named case is the first test class: two separate SQLite files
reconciling ``SUM(amount)`` per ``currency`` with a tolerance.

Hand-counted seeds. SOURCE ``orders``::

    (1, 'USD', 100.0), (2, 'USD', 50.0), (3, 'EUR', 200.0)   -> USD 150, EUR 200
    (4, 'USD', 30.0)                                         -> USD 180
REFERENCE ``orders``::

    (1, 'USD', 100.0), (2, 'USD', 50.0), (3, 'EUR', 199.0)   -> USD 150, EUR 199
    (4, 'USD', 30.0)                                         -> USD 180

So per currency: USD agrees exactly (180 == 180); EUR differs by 1.0
(200 vs 199). A tolerance of 1.5 lets EUR pass; 0.5 does not.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, DQPipelineConfig, RuleConfig, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SOURCE_SEED = """
    CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL);
    INSERT INTO orders (id, currency, amount) VALUES
        (1, 'USD', 100.0), (2, 'USD', 50.0), (3, 'EUR', 200.0), (4, 'USD', 30.0);
"""

REFERENCE_SEED = """
    CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL);
    INSERT INTO orders (id, currency, amount) VALUES
        (1, 'USD', 100.0), (2, 'USD', 50.0), (3, 'EUR', 199.0), (4, 'USD', 30.0);
"""

#: One database holding both sides (same-connection group_by cases).
BOTH_SEED = (
    SOURCE_SEED
    + """
    CREATE TABLE orders_ref (id INTEGER PRIMARY KEY, currency TEXT, amount REAL);
    INSERT INTO orders_ref (id, currency, amount) VALUES
        (1, 'USD', 100.0), (2, 'USD', 50.0), (3, 'EUR', 199.0), (4, 'USD', 30.0);
"""
)


def _source_db(make_sqlite_db: Callable[[str, str], Path], name: str = "source.db") -> Path:
    return make_sqlite_db(name, SOURCE_SEED)


def _reference_db(make_sqlite_db: Callable[[str, str], Path], name: str = "ref.db") -> Path:
    return make_sqlite_db(name, REFERENCE_SEED)


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str = "orders",
    group_by: tuple[str, ...] = (),
) -> RuleConfig:
    """Build a reconciliation rule.

    Args:
        expression: ``ROW_COUNT_MATCH`` or ``AGGREGATE_MATCH``.
        params: The rule's params (reference_table, tolerance, …).
        table: The source table pattern.
        group_by: Segmentation columns.

    Returns:
        The rule.

    Example:
        rule = _rule("AGGREGATE_MATCH", {"reference_table": "orders"})
    """
    return RuleConfig(
        name=f"{expression.lower()}_recon",
        dimension="consistency",
        severity="error",
        scope=RuleScope(table_pattern=table),
        expression=expression,
        params=params,
        group_by=group_by,
    )


def _apply(
    source_dsn: str,
    rules: list[RuleConfig],
    reference_connections: dict[str, ConnectionConfig] | None = None,
) -> list[Any]:
    """Evaluate reconciliation rules against a source database.

    Args:
        source_dsn: The source database DSN.
        rules: The rules to evaluate.
        reference_connections: Named secondary connections, or None.

    Returns:
        The issues the engine produced.

    Example:
        issues = _apply("sqlite:///source.db", [rule], {"ref": ref_cfg})
    """
    config = ConnectionConfig(id="s", dsn=source_dsn)
    issues, _ = apply_rules(
        run_id="run-dqt09",
        connection_config=config,
        rules=rules,
        discovered_tables=discover_schema(config),
        reference_connections=reference_connections or {},
    )
    return issues


class TestCrossConnectionSumPerCurrency:
    """The contract's named case: two databases, SUM(amount) per currency."""

    def test_a_group_within_tolerance_passes(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """EUR differs by 1.0; a tolerance of 1.5 lets every group agree."""
        source = _source_db(make_sqlite_db)
        reference = _reference_db(make_sqlite_db)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "AGGREGATE_MATCH",
            {
                "reference_table": "orders",
                "reference_connection": "ref",
                "column": "amount",
                "aggregate": "SUM",
                "tolerance": 1.5,
            },
            group_by=("currency",),
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert issues == []

    def test_a_group_beyond_tolerance_is_reported(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """EUR differs by 1.0; a tolerance of 0.5 reports exactly that group."""
        source = _source_db(make_sqlite_db)
        reference = _reference_db(make_sqlite_db)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "AGGREGATE_MATCH",
            {
                "reference_table": "orders",
                "reference_connection": "ref",
                "column": "amount",
                "aggregate": "SUM",
                "tolerance": 0.5,
            },
            group_by=("currency",),
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["group_by"] == ["currency"]
        assert evidence["total_groups"] == 2
        assert evidence["mismatch_count"] == 1
        assert evidence["mismatched_groups"] == [
            {
                "group": {"currency": "EUR"},
                "primary_value": 200.0,
                "reference_value": 199.0,
                "difference": 1.0,
            }
        ]
        assert evidence["mismatched_groups_truncated"] is False

    def test_an_exact_comparison_without_tolerance_catches_the_drift(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        source = _source_db(make_sqlite_db)
        reference = _reference_db(make_sqlite_db)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "AGGREGATE_MATCH",
            {
                "reference_table": "orders",
                "reference_connection": "ref",
                "column": "amount",
                "aggregate": "SUM",
            },
            group_by=("currency",),
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert len(issues) == 1
        assert issues[0].evidence["mismatch_count"] == 1

    def test_a_scalar_cross_connection_reconciliation(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No group_by: one number per side, compared in Python."""
        source = _source_db(make_sqlite_db)
        reference = _reference_db(make_sqlite_db)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders", "reference_connection": "ref"},
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        # Both sides have 4 rows: they agree.
        assert issues == []


class TestSameConnectionGroupedBy:
    """group_by segments a reconciliation within one connection."""

    @pytest.fixture
    def both_dsn(self, make_sqlite_db: Callable[[str, str], Path]) -> str:
        return f"sqlite:///{make_sqlite_db('both.db', BOTH_SEED)}"

    def test_groups_are_compared_per_group(self, both_dsn: str) -> None:
        rule = _rule(
            "AGGREGATE_MATCH",
            {"reference_table": "orders_ref", "column": "amount", "aggregate": "SUM"},
            group_by=("currency",),
        )

        issues = _apply(both_dsn, [rule])

        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["total_groups"] == 2
        assert evidence["mismatch_count"] == 1
        assert evidence["mismatched_groups"][0]["group"] == {"currency": "EUR"}

    def test_a_matching_segmentation_produces_nothing(self, both_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders_ref"},
            group_by=("currency",),
        )

        # Both sides: USD 3 rows, EUR 1 row — counts agree per group.
        assert _apply(both_dsn, [rule]) == []


class TestReconciliationRefusals:
    """Misconfiguration is named, never silent."""

    def test_an_unknown_reference_connection_is_named(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        source = _source_db(make_sqlite_db)
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders", "reference_connection": "ghost"},
        )

        issues = _apply(f"sqlite:///{source}", [rule], {})

        assert len(issues) == 1
        assert "ghost" in issues[0].message
        assert issues[0].severity == "error"

    def test_the_group_cap_refuses_loudly(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """More distinct groups than the cap: refuse, do not materialise."""
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        monkeypatch.setattr(rules_module, "_CROSS_CONNECTION_GROUP_CAP", 2)
        # A source with three distinct currencies, and a matching reference.
        source_script = (
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL); "
            "INSERT INTO orders VALUES (1,'A',1.0),(2,'B',2.0),(3,'C',3.0);"
        )
        ref_script = (
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL); "
            "INSERT INTO orders VALUES (1,'A',1.0),(2,'B',2.0),(3,'C',3.0);"
        )
        source = make_sqlite_db("cap_src.db", source_script)
        reference = make_sqlite_db("cap_ref.db", ref_script)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "AGGREGATE_MATCH",
            {
                "reference_table": "orders",
                "reference_connection": "ref",
                "column": "amount",
                "aggregate": "SUM",
            },
            group_by=("currency",),
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "group" in issues[0].message.lower()

    def test_a_grouped_reconciliation_without_a_reference_table_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        source = _source_db(make_sqlite_db)
        rule = _rule(
            "AGGREGATE_MATCH",
            {"column": "amount", "aggregate": "SUM"},
            group_by=("currency",),
        )
        issues = _apply(f"sqlite:///{source}", [rule], {})

        assert len(issues) == 1
        assert "reference_table" in issues[0].message
        assert issues[0].severity == "error"

    def test_an_empty_reference_connection_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        source = _source_db(make_sqlite_db)
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders", "reference_connection": ""},
        )
        issues = _apply(f"sqlite:///{source}", [rule], {})

        assert len(issues) == 1
        assert "non-empty connection name" in issues[0].message
        assert issues[0].severity == "error"


class TestToDecimal:
    """The Decimal conversion the cross-connection comparison rests on."""

    def test_integers_and_decimals_are_exact(self) -> None:
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        assert rules_module._to_decimal(5) == Decimal(5)
        assert rules_module._to_decimal(Decimal("10.5")) == Decimal("10.5")

    def test_floats_go_through_str_to_avoid_binary_drift(self) -> None:
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        # 0.1 + 0.2 in binary float is 0.30000000000000004; Decimal(str(...))
        # keeps the decimal the driver reported, not the binary artifact.
        assert rules_module._to_decimal(0.1) == Decimal("0.1")

    def test_none_stays_none_and_bool_is_refused(self) -> None:
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        assert rules_module._to_decimal(None) is None
        with pytest.raises(rules_module.RuleEvaluationError):
            rules_module._to_decimal(True)


class TestReferenceConnectionIsReadOnly:
    """The config layer refuses a writable reference connection (DQT-09)."""

    def test_a_writable_reference_connection_is_refused_at_load(self) -> None:
        with pytest.raises(Exception, match="read_only"):
            DQPipelineConfig(
                connection_id="pg",
                reference_connections={
                    "ref": ConnectionConfig(id="ref", dsn="sqlite:///r.db", read_only=False)
                },
            )

    def test_the_engine_opens_the_reference_read_only(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The happy path: a read-only reference connection reconciles."""
        source = _source_db(make_sqlite_db)
        reference = _reference_db(make_sqlite_db)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}", read_only=True)
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders", "reference_connection": "ref"},
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert issues == []
        # The reference file was not mutated by the reconciliation.
        connection = sqlite3.connect(str(reference))
        try:
            rows = connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        finally:
            connection.close()
        assert rows == 4


class TestReconciliationFilters:
    """source_filter / reference_filter narrow each side (zero raw SQL)."""

    @pytest.fixture
    def both_dsn(self, make_sqlite_db: Callable[[str, str], Path]) -> str:
        return f"sqlite:///{make_sqlite_db('both_filters.db', BOTH_SEED)}"

    def test_source_filter_narrows_the_source_side(self, both_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT_MATCH",
            {
                "reference_table": "orders_ref",
                "source_filter": {"column": "currency", "op": "equals", "value": "USD"},
            },
        )
        issues = _apply(both_dsn, [rule])

        assert len(issues) == 1
        assert issues[0].evidence["primary_value"] == 3
        assert issues[0].evidence["reference_value"] == 4

    def test_reference_filter_narrows_the_reference_side(self, both_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT_MATCH",
            {
                "reference_table": "orders_ref",
                "reference_filter": {"column": "currency", "op": "equals", "value": "EUR"},
            },
        )
        issues = _apply(both_dsn, [rule])

        assert len(issues) == 1
        assert issues[0].evidence["primary_value"] == 4
        assert issues[0].evidence["reference_value"] == 1

    def test_an_unknown_filter_column_is_named(self, both_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT_MATCH",
            {
                "reference_table": "orders_ref",
                "source_filter": {"column": "nope", "op": "equals", "value": "USD"},
            },
        )
        issues = _apply(both_dsn, [rule])

        assert len(issues) == 1
        assert "nope" in issues[0].message
        assert issues[0].severity == "error"

    def test_a_non_dict_filter_is_refused(self, both_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders_ref", "source_filter": "USD"},
        )
        issues = _apply(both_dsn, [rule])

        assert len(issues) == 1
        assert "filter object" in issues[0].message
        assert issues[0].severity == "error"

    def test_an_invalid_filter_operator_is_refused(self, both_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT_MATCH",
            {
                "reference_table": "orders_ref",
                "source_filter": {"column": "currency", "op": "bogus", "value": "USD"},
            },
        )
        issues = _apply(both_dsn, [rule])

        assert len(issues) == 1
        assert "not a valid filter" in issues[0].message
        assert issues[0].severity == "error"


class TestGroupedEdgeCases:
    """A group present on one side only, and the runtime-error path."""

    def test_a_group_on_one_side_only_is_a_mismatch(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        source_script = (
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL); "
            "INSERT INTO orders VALUES (1,'A',10.0),(2,'B',20.0);"
        )
        ref_script = (
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL); "
            "INSERT INTO orders VALUES (1,'A',10.0);"
        )
        source = make_sqlite_db("oneside_src.db", source_script)
        reference = make_sqlite_db("oneside_ref.db", ref_script)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "AGGREGATE_MATCH",
            {
                "reference_table": "orders",
                "reference_connection": "ref",
                "column": "amount",
                "aggregate": "SUM",
            },
            group_by=("currency",),
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["mismatch_count"] == 1
        # Currency B exists only on the source: its reference side is NULL.
        assert evidence["mismatched_groups"][0]["group"] == {"currency": "B"}
        assert evidence["mismatched_groups"][0]["reference_value"] is None

    def test_a_group_that_is_null_on_both_sides_agrees(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """SUM over an all-NULL group is NULL on both sides: agreeing on
        nothing is agreement, not a mismatch."""
        script = (
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, currency TEXT, amount REAL); "
            "INSERT INTO orders VALUES (1,'C',NULL);"
        )
        source = make_sqlite_db("null_src.db", script)
        reference = make_sqlite_db("null_ref.db", script)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "AGGREGATE_MATCH",
            {
                "reference_table": "orders",
                "reference_connection": "ref",
                "column": "amount",
                "aggregate": "SUM",
            },
            group_by=("currency",),
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert issues == []

    def test_a_pair_fetch_runtime_error_becomes_an_error_issue(
        self, make_sqlite_db: Callable[[str, str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        def _boom(*args: Any, **kwargs: Any) -> list[Any]:
            raise sqlite3.OperationalError("no such table")

        monkeypatch.setattr(rules_module, "_run_pair_fetch", _boom)
        source = _source_db(make_sqlite_db)
        reference = _reference_db(make_sqlite_db)
        ref_cfg = ConnectionConfig(id="ref", dsn=f"sqlite:///{reference}")
        rule = _rule(
            "ROW_COUNT_MATCH",
            {"reference_table": "orders", "reference_connection": "ref"},
        )

        issues = _apply(f"sqlite:///{source}", [rule], {"ref": ref_cfg})

        assert len(issues) == 1
        assert issues[0].severity == "error"


class TestPairFetchDecodeGuard:
    """A pair-fetch check's decode is a guard: reached, it raises, never passes."""

    def test_the_guard_raises_rather_than_reporting_nothing(self) -> None:
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        with pytest.raises(rules_module.RuleEvaluationError, match="pair-fetch"):
            rules_module._pair_fetch_decode_guard(())
