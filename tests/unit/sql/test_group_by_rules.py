"""Segmented checks: ``RuleConfig.group_by`` (parity task DQT-08).

A segmented check evaluates one count-based rule **per group** — per
``branch_id``, or per ``(country, status)`` — in one set-based ``GROUP BY``
pass, and reports the total number of failing groups plus the worst
``MAX_GROUP_EVIDENCE`` groups in ``issue.evidence["failing_groups"]``. The
group set is never materialised on the client: a summary statement answers
the totals in one row, and a bounded top-10 statement names the worst
groups, both constant in group cardinality. Never ``N`` queries for ``N``
groups.

The seed below is hand-counted for every assertion in this file. ``employees``
has ten rows across three branches::

    id  branch  country  email      salary   status     manager_id
    1   1       IR       a@x.com    100.0    active     NULL
    2   1       IR       NULL       200.0    active     1
    3   1       DE       c@x.com    300.0    active     1
    4   2       DE       d@x.com    -50.0    active     3
    5   2       IR       e@x.com    500.0    inactive   3
    6   2       IR       e@x.com    600.0    active     3
    7   3       IR       NULL       700.0    active     NULL
    8   3       DE       NULL       800.0    active     NULL
    9   3       IR       j@x.com    900.0    shipped    NULL
    10  3       DE       k@x.com    1000.0   active     NULL

Hand-counts used below (grouped by ``branch_id`` unless stated):

* ``NOT NULL email`` — b1: 1 (id2), b2: 0, b3: 2 (ids 7,8). 3 groups,
  2 failing, 3 violations, 10 rows.
* ``UNIQUE email`` — COUNT(email) - COUNT(DISTINCT email) per group: b1
  0, b2 1 (e@x.com twice), b3 0. 1 failing group, 1 violation.
* ``RANGE salary [0, 1000]`` — only -50 (id4) is out: b2 1. 1 failing group.
* ``ROW_COUNT [3, 3]`` — group counts are 3, 3, 4; b3 exceeds by 1.
* ``CONDITIONAL_NOT_NULL status='shipped' -> manager_id`` — only id9 is
  shipped and its manager_id is NULL: b3 1.
* ``STRING_LENGTH email min=8`` — every non-NULL email is length 7: b1 2,
  b2 3, b3 2 = 7 violations, 3 failing groups.
* ``REGEX email ^a`` — only a@x.com matches; the other six non-NULL emails
  violate: b1 1, b2 3, b3 2 = 6 violations, 3 failing groups.
* Grouped by ``(branch_id, country)``: six groups, three failing
  ((1,IR), (3,IR), (3,DE)), 3 violations.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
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
from dqt.sql.rules import MAX_GROUP_EVIDENCE, apply_rules
from dqt.sql.schema_discovery import discover_schema
from tests.counting import CountingConnection

SEED = """
    CREATE TABLE employees (
        id INTEGER PRIMARY KEY,
        branch_id INTEGER,
        country TEXT,
        email TEXT,
        salary REAL,
        status TEXT,
        manager_id INTEGER
    );
    INSERT INTO employees (id, branch_id, country, email, salary, status, manager_id) VALUES
        (1, 1, 'IR', 'a@x.com',  100.0, 'active',   NULL),
        (2, 1, 'IR', NULL,       200.0, 'active',   1),
        (3, 1, 'DE', 'c@x.com',  300.0, 'active',   1),
        (4, 2, 'DE', 'd@x.com',  -50.0, 'active',   3),
        (5, 2, 'IR', 'e@x.com',  500.0, 'inactive', 3),
        (6, 2, 'IR', 'e@x.com',  600.0, 'active',   3),
        (7, 3, 'IR', NULL,       700.0, 'active',   NULL),
        (8, 3, 'DE', NULL,       800.0, 'active',   NULL),
        (9, 3, 'IR', 'j@x.com',  900.0, 'shipped',  NULL),
        (10, 3, 'DE', 'k@x.com', 1000.0, 'active',  NULL);
"""


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///employees.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(
    expression: str,
    group_by: tuple[str, ...],
    *,
    table: str = "employees",
    column: str | None = None,
    params: dict[str, Any] | None = None,
    thresholds: RuleThresholds | None = None,
    severity: str = "error",
    dimension: str = "completeness",
    row_filter: RuleFilter | None = None,
) -> RuleConfig:
    """Build one segmented rule.

    Args:
        expression: The rule expression.
        group_by: The segmentation columns.
        table: The target table pattern.
        column: The target column, or None for a table-level expression.
        params: The rule's params dict.
        thresholds: Optional ladder.
        severity: The rule's severity.
        dimension: The rule's dimension.
        row_filter: Optional row filter.

    Returns:
        The rule config.

    Example:
        rule = _rule("NOT NULL", ("branch_id",), column="email")
    """
    scope = (
        RuleScope(table_pattern=table, column_pattern=column)
        if column is not None
        else RuleScope(table_pattern=table)
    )
    return RuleConfig(
        name=f"seg_{expression.lower().replace(' ', '_')}",
        dimension=dimension,
        severity=severity,
        scope=scope,
        expression=expression,
        params=params or {},
        group_by=group_by,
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
        issues = _apply(dsn, _rule("NOT NULL", ("branch_id",), column="email"))
    """
    cfg = _conn_cfg(sqlite_dsn)
    issues, _ = apply_rules(
        run_id="run-dqt08",
        connection_config=cfg,
        rules=[rule],
        discovered_tables=discover_schema(cfg),
    )
    return issues


@pytest.fixture
def employees_db(make_sqlite_db: Callable[[str, str], Path]) -> Path:
    """The hand-counted employees seed, as a SQLite file."""
    return make_sqlite_db("employees.db", SEED)


@pytest.fixture
def sqlite_dsn(employees_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{employees_db}"


class TestSegmentedNotNothingVerdicts:
    """The hand-counted NOT NULL segmentation: pass / warn / fail."""

    def test_a_clean_segmentation_produces_no_issue(self, sqlite_dsn: str) -> None:
        """salary has no NULLs, so every group is clean."""
        rule = _rule("NOT NULL", ("branch_id",), column="salary")

        assert _apply(sqlite_dsn, rule) == []

    def test_the_hand_counted_group_facts(self, sqlite_dsn: str) -> None:
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["group_by"] == ["branch_id"]
        assert evidence["total_groups"] == 3
        assert evidence["failing_group_count"] == 2
        assert evidence["total_violations"] == 3
        assert evidence["total_rows"] == 10
        assert evidence["failing_groups_truncated"] is False

    def test_the_worst_groups_come_first_and_are_bounded(self, sqlite_dsn: str) -> None:
        """Branch 3 (2 violations) before branch 1 (1); branch 2 is clean
        and therefore absent from the evidence."""
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_groups"] == [
            {"group": {"branch_id": 3}, "rows": 4, "violations": 2},
            {"group": {"branch_id": 1}, "rows": 3, "violations": 1},
        ]

    def test_a_warn_tier_ladders_the_grouped_count(self, sqlite_dsn: str) -> None:
        """3 violations: at/above warn_at=2, below fail_at=5 -> warning."""
        rule = _rule(
            "NOT NULL",
            ("branch_id",),
            column="email",
            thresholds=RuleThresholds(warn_at=2, fail_at=5),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_a_fail_tier_keeps_the_rule_severity(self, sqlite_dsn: str) -> None:
        """3 violations reach fail_at=3 -> the rule's own severity."""
        rule = _rule(
            "NOT NULL",
            ("branch_id",),
            column="email",
            thresholds=RuleThresholds(warn_at=1, fail_at=3),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert issues[0].evidence["threshold_tier"] == "fail"

    def test_below_both_bounds_reports_nothing(self, sqlite_dsn: str) -> None:
        """A ladder with a fail bound above the count reports nothing."""
        rule = _rule(
            "NOT NULL",
            ("branch_id",),
            column="email",
            thresholds=RuleThresholds(warn_at=10, fail_at=20),
        )

        assert _apply(sqlite_dsn, rule) == []


class TestSegmentedMultiColumnGrouping:
    """Segmentation on more than one column."""

    def test_a_two_column_segmentation_hand_count(self, sqlite_dsn: str) -> None:
        rule = _rule("NOT NULL", ("branch_id", "country"), column="email")
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["group_by"] == ["branch_id", "country"]
        assert evidence["total_groups"] == 6
        assert evidence["failing_group_count"] == 3
        assert evidence["total_violations"] == 3
        # The three failing pairs, each with one violation.
        failing = {tuple(sorted(item["group"].items())) for item in evidence["failing_groups"]}
        assert failing == {
            (("branch_id", 1), ("country", "IR")),
            (("branch_id", 3), ("country", "IR")),
            (("branch_id", 3), ("country", "DE")),
        }


class TestSegmentedOtherExpressions:
    """Every groupable expression segments, hand-counted."""

    def test_unique_counts_the_duplicate_extras_per_group(self, sqlite_dsn: str) -> None:
        rule = _rule("UNIQUE", ("branch_id",), column="email", dimension="uniqueness")
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 1
        assert evidence["total_violations"] == 1
        assert evidence["failing_groups"] == [
            {"group": {"branch_id": 2}, "rows": 3, "violations": 1}
        ]

    def test_range_judges_each_groups_values(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "RANGE",
            ("branch_id",),
            column="salary",
            params={"min": 0, "max": 1000},
            dimension="validity",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 1
        assert evidence["total_violations"] == 1
        assert evidence["failing_groups"][0]["group"] == {"branch_id": 2}

    def test_row_count_judges_each_groups_volume(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "ROW_COUNT",
            ("branch_id",),
            params={"min": 3, "max": 3},
            dimension="consistency",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 1
        assert evidence["total_violations"] == 1
        assert evidence["failing_groups"] == [
            {"group": {"branch_id": 3}, "rows": 4, "violations": 1}
        ]

    def test_conditional_not_null_segments(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "CONDITIONAL_NOT_NULL",
            ("branch_id",),
            params={
                "when_column": "status",
                "then_column": "manager_id",
                "when_equals": "shipped",
            },
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 1
        assert evidence["total_violations"] == 1
        assert evidence["failing_groups"][0]["group"] == {"branch_id": 3}

    def test_string_length_segments(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "STRING_LENGTH",
            ("branch_id",),
            column="email",
            params={"min": 8},
            dimension="validity",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 3
        assert evidence["total_violations"] == 7

    def test_regex_segments(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "REGEX",
            ("branch_id",),
            column="email",
            params={"pattern": "^a"},
            dimension="validity",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 3
        assert evidence["total_violations"] == 6

    def test_whitespace_segments(self, sqlite_dsn: str) -> None:
        """No email has leading/trailing whitespace: a clean segmentation."""
        rule = _rule(
            "WHITESPACE",
            ("branch_id",),
            column="email",
            params={"mode": "leading_or_trailing"},
            dimension="validity",
        )

        assert _apply(sqlite_dsn, rule) == []

    def test_not_null_with_sentinels_widens_the_missing_set(self, sqlite_dsn: str) -> None:
        """The coded sentinel e@x.com (ids 5, 6) joins the NULLs: b1 1, b2 2,
        b3 2 = 5 violations across 3 failing groups."""
        rule = _rule(
            "NOT NULL",
            ("branch_id",),
            column="email",
            params={"sentinels": ["e@x.com"]},
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["total_violations"] == 5
        assert evidence["failing_group_count"] == 3

    def test_row_count_with_only_a_minimum_judges_the_shortfall(self, sqlite_dsn: str) -> None:
        """min=4: b1 and b2 have 3 rows (short by 1 each), b3 has 4 (ok)."""
        rule = _rule(
            "ROW_COUNT",
            ("branch_id",),
            params={"min": 4},
            dimension="consistency",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 2
        assert evidence["total_violations"] == 2

    def test_row_count_with_only_a_maximum_judges_the_excess(self, sqlite_dsn: str) -> None:
        """max=3: only b3 has 4 rows (over by 1)."""
        rule = _rule(
            "ROW_COUNT",
            ("branch_id",),
            params={"max": 3},
            dimension="consistency",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 1
        assert evidence["total_violations"] == 1
        assert evidence["failing_groups"][0]["group"] == {"branch_id": 3}

    def test_column_order_segments(self, sqlite_dsn: str) -> None:
        """id < salary violates when id >= salary: only row 4 (4 >= -50)."""
        rule = _rule(
            "COLUMN_ORDER",
            ("branch_id",),
            params={"left_column": "id", "right_column": "salary", "op": "<"},
            dimension="consistency",
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["failing_group_count"] == 1
        assert evidence["total_violations"] == 1
        assert evidence["failing_groups"][0]["group"] == {"branch_id": 2}


class TestSegmentedWithFilter:
    """A row filter and group_by compose: the filtered table is grouped."""

    def test_the_filtered_population_is_segmented(self, sqlite_dsn: str) -> None:
        """status='active' drops ids 5 (inactive) and 9 (shipped): the
        active rows are b1 {1,2,3}, b2 {4,6}, b3 {7,8,10} -> 1, 0, 2
        violations across 8 rows."""
        rule = _rule(
            "NOT NULL",
            ("branch_id",),
            column="email",
            row_filter=RuleFilter(column="status", op="equals", value="active"),
        )
        evidence = _apply(sqlite_dsn, rule)[0].evidence

        assert evidence["total_groups"] == 3
        assert evidence["failing_group_count"] == 2
        assert evidence["total_violations"] == 3
        assert evidence["total_rows"] == 8


class TestSegmentedCostIsBounded:
    """The query count does not grow with group cardinality."""

    @staticmethod
    def _high_cardinality_seed(n_branches: int) -> str:
        """Build an employees seed with one NULL email per branch.

        Args:
            n_branches: How many distinct ``branch_id`` values to create.

        Returns:
            A DDL/DML script.

        Example:
            script = TestSegmentedCostIsBounded._high_cardinality_seed(30)
        """
        rows: list[str] = []
        index = 1
        for branch in range(1, n_branches + 1):
            rows.append(f"({index}, {branch}, 'IR', 'x{index}@x.com', 100.0, 'active', NULL)")
            index += 1
            rows.append(f"({index}, {branch}, 'IR', NULL, 200.0, 'active', NULL)")
            index += 1
        inserts = ",\n        ".join(rows)
        return (
            "CREATE TABLE employees (id INTEGER PRIMARY KEY, branch_id INTEGER, "
            "country TEXT, email TEXT, salary REAL, status TEXT, manager_id INTEGER); "
            f"INSERT INTO employees (id, branch_id, country, email, salary, status, "
            f"manager_id) VALUES {inserts};"
        )

    @pytest.fixture
    def run_and_count(
        self, make_sqlite_db: Callable[[str, str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> Callable[[str, RuleConfig], list[str]]:
        """Evaluate one rule with a counting connection; return the statements.

        Args:
            make_sqlite_db: Factory fixture building a SQLite file.
            monkeypatch: Hands the engine a counting connection.

        Returns:
            A callable taking a seed script and a rule, returning the
            statements apply_rules ran.

        Example:
            statements = run_and_count(SEED, rule)
        """
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        real_connect = rules_module.get_connection

        def _run(script: str, rule: RuleConfig) -> list[str]:
            db_file = make_sqlite_db(f"count_{abs(hash(script)) % 10**8}.db", script)
            config = _conn_cfg(f"sqlite:///{db_file}")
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
                rules=[rule],
                discovered_tables=tables,
            )
            return seen

        return _run

    def test_the_statement_count_is_constant_in_group_cardinality(
        self, run_and_count: Callable[[str, RuleConfig], list[str]]
    ) -> None:
        """3 branches and 30 branches cost the same number of statements."""
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        small = run_and_count(self._high_cardinality_seed(3), rule)
        large = run_and_count(self._high_cardinality_seed(30), rule)

        assert len(small) == len(large)

    def test_exactly_two_grouped_statements_run(
        self, run_and_count: Callable[[str, RuleConfig], list[str]]
    ) -> None:
        """One summary and one bounded top-10 fetch — and nothing else."""
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        statements = run_and_count(self._high_cardinality_seed(30), rule)
        grouped = [statement for statement in statements if "GROUP BY" in statement]

        assert len(grouped) == 2

    def test_the_evidence_is_capped_and_truncation_flagged(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """30 failing groups, but the evidence names at most the worst ten,
        and says so."""
        db_file = make_sqlite_db("big.db", self._high_cardinality_seed(30))
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        evidence = _apply(f"sqlite:///{db_file}", rule)[0].evidence

        assert evidence["failing_group_count"] == 30
        assert len(evidence["failing_groups"]) == MAX_GROUP_EVIDENCE
        assert evidence["failing_groups_truncated"] is True


class TestSegmentedRefusesLoudly:
    """Bad group_by and unsupported expressions are named errors."""

    @pytest.mark.parametrize(
        ("expression", "params", "column"),
        [
            ("SCHEMA_SPEC", {"expected_columns": {"id": {"type": "INTEGER"}}}, None),
            ("SCHEMA_MATCH", {"reference_table": "other"}, None),
            ("FRESHNESS", {"column": "salary", "max_age": 1, "unit": "day"}, None),
            ("AGGREGATE_RANGE", {"func": "AVG", "min": 0}, "salary"),
            ("TEMPORAL_WINDOW", {"parent_table": "x", "event_column": "y"}, None),
        ],
    )
    def test_unsupported_expressions_refuse_group_by_by_name(
        self, sqlite_dsn: str, expression: str, params: dict[str, Any], column: str | None
    ) -> None:
        rule = _rule(expression, ("branch_id",), params=params, column=column)
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "group_by" in issues[0].message
        assert expression in issues[0].message

    def test_an_unknown_group_column_is_named(self, sqlite_dsn: str) -> None:
        rule = _rule("NOT NULL", ("nope",), column="email")
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert "nope" in issues[0].message
        assert issues[0].severity == "error"

    def test_an_injection_string_is_a_named_error_and_the_table_survives(
        self, employees_db: Path
    ) -> None:
        """The group column is checked against the discovered schema, so an
        injection string never reaches SQL — and the table stands."""
        dsn = f"sqlite:///{employees_db}"
        rule = _rule("NOT NULL", ("branch_id; DROP TABLE employees; --",), column="email")
        issues = _apply(dsn, rule)

        assert len(issues) == 1
        assert "DROP TABLE" in issues[0].message

        connection = sqlite3.connect(str(employees_db))
        try:
            rows = connection.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        finally:
            connection.close()
        assert rows == 10

    def test_sample_rows_is_refused_with_group_by(self, sqlite_dsn: str) -> None:
        rule = _rule("NOT NULL", ("branch_id",), column="email", params={"sample_rows": True})
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert "sample_rows" in issues[0].message
        assert issues[0].severity == "error"

    def test_column_order_same_column_is_refused(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "COLUMN_ORDER",
            ("branch_id",),
            params={"left_column": "salary", "right_column": "salary", "op": "<"},
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert "must differ" in issues[0].message

    def test_column_order_multiple_columns_is_refused(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "COLUMN_ORDER",
            ("branch_id",),
            params={"left_column": ["id", "salary"], "right_column": "id", "op": "<"},
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert "exactly one column" in issues[0].message

    def test_regex_without_a_pattern_is_refused(self, sqlite_dsn: str) -> None:
        rule = _rule("REGEX", ("branch_id",), column="email", params={})
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert "params.pattern" in issues[0].message

    def test_conditional_without_when_equals_is_refused(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "CONDITIONAL_NOT_NULL",
            ("branch_id",),
            params={"when_column": "status", "then_column": "manager_id"},
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert "when_equals" in issues[0].message

    def test_a_segmented_runtime_error_becomes_an_error_issue(
        self, sqlite_dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure while running a segmented check is reported as an error
        naming the rule — not swallowed, and not crashing the whole run."""
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        def _boom(*args: Any, **kwargs: Any) -> list[Any]:
            raise sqlite3.OperationalError("no such table: employees")

        monkeypatch.setattr(rules_module, "_run_segmented_check", _boom)
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "error"


class TestSegmentedEmptyTable:
    """A segmented check answers on an empty table (the NEW-P lesson)."""

    def test_an_empty_table_is_a_clean_verdict(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        empty = make_sqlite_db(
            "empty.db",
            "CREATE TABLE employees (id INTEGER PRIMARY KEY, branch_id INTEGER, "
            "email TEXT, salary REAL, status TEXT, manager_id INTEGER);",
        )
        rule = _rule("NOT NULL", ("branch_id",), column="email")

        assert _apply(f"sqlite:///{empty}", rule) == []


class TestSegmentedDecodeGuard:
    """A segmented check's decode is a guard: reached, it raises, never passes."""

    def test_the_guard_raises_rather_than_reporting_nothing(self) -> None:
        """apply_rules pulls segmented checks out of the shared-scan grouping,
        so this decode never runs in a real pass. If a future change ever let
        a segmented check reach the aggregate path, it would raise here rather
        than silently report a clean verdict (the NEW-Q rule on the engine's
        own wiring)."""
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        with pytest.raises(rules_module.RuleEvaluationError, match="segmented"):
            rules_module._segmented_decode_guard(())


class TestGroupByFieldValidation:
    """The model-level bounds on ``RuleConfig.group_by``."""

    def test_the_default_is_empty(self) -> None:
        rule = _rule("NOT NULL", (), column="email")

        assert rule.group_by == ()

    def test_a_yaml_list_is_coerced_to_a_tuple(self) -> None:
        rule = RuleConfig.model_validate(
            {
                "name": "r",
                "dimension": "completeness",
                "severity": "error",
                "scope": {"table_pattern": "employees", "column_pattern": "email"},
                "expression": "NOT NULL",
                "group_by": ["branch_id", "country"],
            }
        )

        assert rule.group_by == ("branch_id", "country")

    def test_more_than_four_columns_is_refused(self) -> None:
        with pytest.raises(Exception, match="at most 4"):
            _rule("NOT NULL", ("a", "b", "c", "d", "e"), column="email")

    def test_an_empty_column_is_refused(self) -> None:
        with pytest.raises(Exception, match="non-empty"):
            _rule("NOT NULL", ("",), column="email")

    def test_a_blank_column_is_refused(self) -> None:
        with pytest.raises(Exception, match="non-empty"):
            _rule("NOT NULL", ("   ",), column="email")


class TestSegmentedInternalsRefuseUnexpectedExpressions:
    """The internal dispatchers refuse expressions they do not handle.

    The public path validates the expression before these run, so their
    trailing refusals are a second line of defence; these tests pin that a
    caller bypassing the public gate would still be refused loudly rather
    than silently mis-segmented.
    """

    @pytest.fixture
    def inputs(self, sqlite_dsn: str) -> tuple[Any, ...]:
        """The (module, rule, table, dialect) the dispatchers need."""
        import dqt.sql.rules as rules_module  # noqa: PLC0415

        cfg = _conn_cfg(sqlite_dsn)
        tables = discover_schema(cfg)
        dialect = rules_module.get_dialect_for(cfg)
        rule = _rule("NOT NULL", ("branch_id",), column="email")
        return rules_module, rule, tables[0], dialect

    def test_the_predicate_dispatcher_refuses_a_non_predicate_expression(
        self, inputs: tuple[Any, ...]
    ) -> None:
        rules_module, rule, table, dialect = inputs

        with pytest.raises(rules_module.RuleEvaluationError, match="group_by"):
            rules_module._segmented_predicate("UNIQUE", rule, table, "email", dialect, None)

    def test_the_violations_dispatcher_refuses_a_non_groupable_expression(
        self, inputs: tuple[Any, ...]
    ) -> None:
        rules_module, rule, table, dialect = inputs

        with pytest.raises(rules_module.RuleEvaluationError, match="group_by"):
            rules_module._segmented_violations("SCHEMA_MATCH", rule, table, None, dialect, None)
