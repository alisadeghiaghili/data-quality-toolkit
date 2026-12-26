"""Cross-table reconciliation rules: ROW_COUNT_MATCH and AGGREGATE_MATCH.

Phase 1.2 of the competitive parity roadmap: a DBA's daily work is proving
two stores agree — staging against production after a migration, a replica
against its source, a warehouse table against the system of record. DQT's
rules were single-table; dbt-expectations, Soda's reconciliation block and
dqx's compare_datasets all treat cross-table agreement as a first-class
check, and the design borrowed here is theirs: compare an aggregate of one
table against the same aggregate of another, with an explicit tolerance.

Three properties these tests hold hardest, because each one has already
bitten this repository somewhere:

1. **Empty tables are a verdict, not an error.** The existing scalar-subquery
   table checks return zero rows — and therefore an evaluation error — on an
   empty table (recorded as NEW-P; not fixed here, out of scope). The
   reconciliation fragments are deliberately shaped to avoid that: each side
   is a one-row derived table, CROSS JOINed, so the statement answers even
   when both tables are empty — which is precisely when "the staging load
   produced nothing" must be reported, not crashed on.
2. **Evidence is JSON-safe at the source.** A PostgreSQL ``SUM(numeric)``
   arrives as ``Decimal``, which ``json.dumps`` refuses (NEW-AF). The decode
   coerces every value before it reaches an issue, and the storage layer got
   ``default=str`` as defence in depth.
3. **The closed set stays closed.** Unknown aggregate, unknown expression,
   missing reference: each is a configuration mistake reported as an
   error-severity issue, never a driver error mid-scan and never silence.

Tolerance semantics, fixed here and documented in the docs: a difference of
zero always passes; otherwise an absolute ``tolerance`` or a
``tolerance_percent`` of the **reference** value passes it; with neither
parameter the comparison is exact. ``bool`` is not a number and is refused.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.sql.rules import _json_safe_evidence_value, _within_tolerance, apply_rules
from dqt.sql.schema_discovery import discover_schema

# Hand-derived from the seed below:
#   orders            : 3 rows, SUM(amount) = 175.5, AVG = 58.5,
#                       MIN = 25.5, MAX = 100.0, COUNT(amount) = 3
#   orders_snapshot   : 2 rows, SUM = 150.0, AVG = 75.0,
#                       MIN = 50.0, MAX = 100.0, COUNT = 2
#   orders_copy       : identical to orders
#   ROW_COUNT orders vs snapshot: diff 1 (3 vs 2)
#   SUM orders vs snapshot:      diff 25.5 (175.5 vs 150.0)
#   MIN orders vs snapshot:      diff 24.5 (25.5 vs 50.0)
SEEDED = """
    CREATE TABLE orders (id INTEGER PRIMARY KEY, amount REAL, status TEXT);
    INSERT INTO orders (id, amount, status) VALUES
        (1, 100.0, 'a'), (2, 50.0, 'b'), (3, 25.5, 'a');
    CREATE TABLE orders_snapshot (id INTEGER PRIMARY KEY, amount REAL, status TEXT);
    INSERT INTO orders_snapshot (id, amount, status) VALUES
        (1, 100.0, 'a'), (2, 50.0, 'b');
    CREATE TABLE orders_copy (id INTEGER PRIMARY KEY, amount REAL, status TEXT);
    INSERT INTO orders_copy (id, amount, status) VALUES
        (1, 100.0, 'a'), (2, 50.0, 'b'), (3, 25.5, 'a');
    CREATE TABLE empty_orders (id INTEGER PRIMARY KEY, amount REAL);
    CREATE TABLE empty_copy (id INTEGER PRIMARY KEY, amount REAL);
    CREATE TABLE all_null (id INTEGER PRIMARY KEY, amount REAL);
    INSERT INTO all_null (id, amount) VALUES (1, NULL), (2, NULL);
"""


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str = "orders",
    dimension: str = "consistency",
) -> RuleConfig:
    """Build a table-scoped rule against ``orders`` by default.

    Args:
        expression: The rule expression.
        params: Its parameters.
        table: The target table pattern.
        dimension: The dimension the rule reports under.

    Returns:
        The rule.

    Example:
        rule = _rule("ROW_COUNT_MATCH", {"reference_table": "orders_snapshot"})
    """
    return RuleConfig(
        name=expression.lower(),
        dimension=dimension,
        severity="error",
        scope=RuleScope(table_pattern=table),
        expression=expression,
        params=params,
    )


def _run(
    make_sqlite_db: Callable[[str, str], Path],
    name: str,
    rules: list[RuleConfig],
    script: str = SEEDED,
) -> tuple[list[Any], list[Any]]:
    """Evaluate rules against a seeded SQLite database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        name: Distinct database filename.
        rules: The rules to evaluate.
        script: The seed script.

    Returns:
        The issues and the per-rule summaries.

    Example:
        issues, runs = _run(make_sqlite_db, "a.db", [rule])
    """
    db_file = make_sqlite_db(name, script)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
    return apply_rules("run-1", config, rules, discover_schema(config))


class TestRowCountMatch:
    """The row-count rung: the reconciliation every DBA runs by hand."""

    def test_identical_counts_pass(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "rc_match.db",
            [_rule("ROW_COUNT_MATCH", {"reference_table": "orders_copy"})],
        )
        assert issues == []
        assert runs[0].targets_checked == 1
        assert runs[0].targets_failed == 0

    def test_different_counts_fail_with_the_numbers(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """3 rows against 2: the issue must carry both counts and the
        difference, hand-counted from the seed."""
        issues, runs = _run(
            make_sqlite_db,
            "rc_diff.db",
            [_rule("ROW_COUNT_MATCH", {"reference_table": "orders_snapshot"})],
        )
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["primary_value"] == 3
        assert evidence["reference_value"] == 2
        assert evidence["difference"] == 1
        assert runs[0].targets_failed == 1

    def test_an_absolute_tolerance_covers_the_gap(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "rc_tol.db",
            [
                _rule(
                    "ROW_COUNT_MATCH",
                    {"reference_table": "orders_snapshot", "tolerance": 1},
                )
            ],
        )
        assert issues == []

    def test_a_tolerance_below_the_gap_still_fails(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "rc_tol_fail.db",
            [
                _rule(
                    "ROW_COUNT_MATCH",
                    {"reference_table": "orders_snapshot", "tolerance": 0.5},
                )
            ],
        )
        assert len(issues) == 1

    def test_a_percent_tolerance_is_relative_to_the_reference(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """diff 1 against reference 2 is 50%: 50 passes, 40 does not."""
        pass_issues, _ = _run(
            make_sqlite_db,
            "rc_pct.db",
            [
                _rule(
                    "ROW_COUNT_MATCH",
                    {"reference_table": "orders_snapshot", "tolerance_percent": 50},
                )
            ],
        )
        assert pass_issues == []
        fail_issues, _ = _run(
            make_sqlite_db,
            "rc_pct_fail.db",
            [
                _rule(
                    "ROW_COUNT_MATCH",
                    {"reference_table": "orders_snapshot", "tolerance_percent": 40},
                )
            ],
        )
        assert len(fail_issues) == 1

    def test_two_empty_tables_pass(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """The empty-safety proof: an empty staging table is a verdict
        (0 == 0, they agree), never an evaluation error. The existing
        scalar-subquery checks fail exactly here — NEW-P."""
        issues, runs = _run(
            make_sqlite_db,
            "rc_empty.db",
            [_rule("ROW_COUNT_MATCH", {"reference_table": "empty_copy"}, table="empty_orders")],
        )
        assert issues == []
        assert runs[0].targets_checked == 1

    def test_empty_against_non_empty_fails(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The load produced nothing while the source has rows — the single
        most important reconciliation finding there is."""
        issues, _ = _run(
            make_sqlite_db,
            "rc_empty_vs.db",
            [_rule("ROW_COUNT_MATCH", {"reference_table": "orders"}, table="empty_orders")],
        )
        assert len(issues) == 1
        assert issues[0].evidence["primary_value"] == 0
        assert issues[0].evidence["reference_value"] == 3

    def test_the_expression_is_case_insensitive(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "rc_lower.db",
            [_rule("row_count_match", {"reference_table": "orders_copy"})],
        )
        assert issues == []


class TestAggregateMatch:
    """SUM/AVG/MIN/MAX/COUNT of one column against the same of another."""

    @pytest.mark.parametrize(
        ("aggregate", "primary_expected", "reference_expected"),
        [
            ("SUM", 175.5, 150.0),
            ("AVG", 58.5, 75.0),
            ("MIN", 25.5, 50.0),
            ("MAX", 100.0, 100.0),
            ("COUNT", 3, 2),
        ],
    )
    def test_every_aggregate_reports_its_values(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        aggregate: str,
        primary_expected: float,
        reference_expected: float,
    ) -> None:
        """Hand-counted from the seed; MAX agrees (100.0 both sides) so this
        also proves a match carries no issue while every other rung fails."""
        issues, _ = _run(
            make_sqlite_db,
            f"agg_{aggregate.lower()}.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_snapshot",
                        "column": "amount",
                        "aggregate": aggregate,
                    },
                )
            ],
        )
        if aggregate == "MAX":
            assert issues == []
        else:
            assert len(issues) == 1
            evidence = issues[0].evidence
            assert evidence["primary_value"] == pytest.approx(primary_expected)
            assert evidence["reference_value"] == pytest.approx(reference_expected)
            assert evidence["aggregate"] == aggregate
            assert evidence["column"] == "amount"

    def test_an_identical_table_matches_every_aggregate(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "agg_copy.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_copy",
                        "column": "amount",
                        "aggregate": "SUM",
                    },
                )
            ],
        )
        assert issues == []

    def test_both_sides_null_is_a_match(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """SUM over an all-NULL column is NULL on both sides: the tables
        agree that there is no value. Agreeing on nothing is agreement."""
        issues, _ = _run(
            make_sqlite_db,
            "agg_null.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "all_null",
                        "column": "amount",
                        "aggregate": "SUM",
                    },
                    table="all_null",
                )
            ],
        )
        assert issues == []

    def test_one_side_null_is_a_finding(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """One side has no value and the other does: they disagree, and the
        issue must say which side is NULL rather than comparing against it."""
        issues, _ = _run(
            make_sqlite_db,
            "agg_one_null.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders",
                        "column": "amount",
                        "aggregate": "SUM",
                    },
                    table="all_null",
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].evidence["primary_value"] is None
        assert issues[0].evidence["reference_value"] is not None

    def test_an_unsupported_type_is_refused_by_name(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """SUM over TEXT is not meaningful; the dialect says so and the rule
        reports an error issue naming the type, not a driver crash."""
        issues, runs = _run(
            make_sqlite_db,
            "agg_text.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_snapshot",
                        "column": "status",
                        "aggregate": "SUM",
                    },
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "SUM" in issues[0].message
        assert runs[0].targets_error == 1

    def test_an_unknown_aggregate_is_refused_with_the_closed_set(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "agg_unknown.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_snapshot",
                        "column": "amount",
                        "aggregate": "MEDIAN",
                    },
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        for allowed in ("SUM", "AVG", "MIN", "MAX", "COUNT"):
            assert allowed in issues[0].message

    def test_a_missing_or_unknown_column_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        missing, _ = _run(
            make_sqlite_db,
            "agg_nocol.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {"reference_table": "orders_snapshot", "aggregate": "SUM"},
                )
            ],
        )
        assert len(missing) == 1
        assert missing[0].severity == "error"

        unknown, _ = _run(
            make_sqlite_db,
            "agg_badcol.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_snapshot",
                        "column": "nonexistent",
                        "aggregate": "SUM",
                    },
                )
            ],
        )
        assert len(unknown) == 1
        assert unknown[0].severity == "error"

    def test_a_multi_column_aggregate_match_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """AGGREGATE_MATCH takes exactly one column; a list is a configuration
        mistake, named as one at compile time."""
        issues, _ = _run(
            make_sqlite_db,
            "agg_multicol.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_snapshot",
                        "column": ["amount", "status"],
                        "aggregate": "SUM",
                    },
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "exactly one column" in issues[0].message

    def test_a_min_over_an_unorderable_type_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """MIN/MAX over BLOB is not meaningful; the dialect refuses by name.

        The min/max type-support gate is separate from the SUM/AVG one — a
        type can be orderable-but-not-averageable, or neither, and each gate
        is checked on its own. BLOB is the type SQLite stores but cannot
        order, so MIN over it is refused at compile time.
        """
        issues, _ = _run(
            make_sqlite_db,
            "agg_blob.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "ref_blob",
                        "column": "data",
                        "aggregate": "MIN",
                    },
                    table="blob_t",
                )
            ],
            script="""
                CREATE TABLE blob_t (id INTEGER PRIMARY KEY, data BLOB);
                INSERT INTO blob_t VALUES (1, x'00');
                CREATE TABLE ref_blob (id INTEGER PRIMARY KEY, data BLOB);
                INSERT INTO ref_blob VALUES (1, x'00');
            """,
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "not meaningful" in issues[0].message

    def test_a_missing_reference_table_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "agg_noref.db",
            [_rule("AGGREGATE_MATCH", {"column": "amount", "aggregate": "SUM"})],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "reference_table" in issues[0].message

    def test_a_missing_reference_table_fails_at_the_database_when_named(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """A reference that parses but does not exist is the database's to
        report — the same contract FOREIGN_KEY keeps: compile validates the
        shape, the server validates existence, and either way the rule
        produces an error issue, never silence."""
        issues, runs = _run(
            make_sqlite_db,
            "agg_ghost.db",
            [
                _rule(
                    "ROW_COUNT_MATCH",
                    {"reference_table": "no_such_table"},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1


class TestToleranceSemantics:
    """The comparison is unit-tested directly: the decode above rides it."""

    def test_zero_difference_always_passes(self) -> None:
        assert _within_tolerance(0.0, 5.0, None, None) is True
        assert _within_tolerance(0.0, 5.0, 0.0, 0.0) is True

    def test_absolute_and_percent_rungs(self) -> None:
        assert _within_tolerance(5.0, 100.0, 5.0, None) is True
        assert _within_tolerance(5.0, 100.0, 4.9, None) is False
        assert _within_tolerance(5.0, 100.0, None, 5.0) is True
        assert _within_tolerance(6.0, 100.0, None, 5.0) is False

    def test_either_rung_satisfies(self) -> None:
        """Both given: passing either is passing — documented, not guessed."""
        assert _within_tolerance(5.0, 100.0, 4.0, 5.0) is True

    def test_a_zero_reference_has_no_percent_meaning(self) -> None:
        """10% of zero is zero: a non-zero difference against a zero
        reference fails, and only an absolute tolerance can save it."""
        assert _within_tolerance(1.0, 0.0, None, 10.0) is False
        assert _within_tolerance(1.0, 0.0, 1.0, None) is True

    def test_exact_is_the_default(self) -> None:
        assert _within_tolerance(0.5, 100.0, None, None) is False


class TestNegativeAndNonNumericTolerances:
    """A tolerance is a number ≥ 0, or the rule says so before running."""

    @pytest.mark.parametrize("bad", [-1, "five", True, None])
    def test_a_bad_tolerance_is_an_error_issue(
        self, make_sqlite_db: Callable[[str, str], Path], bad: Any
    ) -> None:
        """bool is an int in Python and is refused on purpose: `tolerance:
        true` is a YAML typo waiting to happen, and True-as-1 would pass
        silently."""
        params: dict[str, Any] = {"reference_table": "orders_snapshot", "tolerance": bad}
        issues, runs = _run(make_sqlite_db, f"tol_{bad}.db", [_rule("ROW_COUNT_MATCH", params)])
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1


class TestEvidenceIsJsonSafe:
    """The NEW-AF lesson, applied at the source: whatever the driver
    returned, the evidence must survive json.dumps."""

    def test_the_helper_handles_what_drivers_return(self) -> None:
        assert _json_safe_evidence_value(3) == 3
        assert _json_safe_evidence_value(2.5) == 2.5
        assert _json_safe_evidence_value("x") == "x"
        assert _json_safe_evidence_value(None) is None
        assert _json_safe_evidence_value(True) is True
        assert _json_safe_evidence_value(Decimal("12.50")) == "12.50"
        assert _json_safe_evidence_value(date(2024, 1, 2)) == "2024-01-02"
        assert _json_safe_evidence_value(datetime(2024, 1, 2, 3, 4, 5)) == "2024-01-02T03:04:05"

    def test_bytes_are_bounded_hex(self) -> None:
        safe = _json_safe_evidence_value(b"\x00\xff" * 100)
        assert isinstance(safe, str)
        assert len(safe) < 200  # bounded, not the whole value

    def test_an_issue_evidence_survives_json_after_a_real_run(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "json_safe.db",
            [
                _rule(
                    "AGGREGATE_MATCH",
                    {
                        "reference_table": "orders_snapshot",
                        "column": "amount",
                        "aggregate": "AVG",
                    },
                )
            ],
        )
        assert len(issues) == 1
        assert json.dumps(issues[0].evidence)  # must not raise


class TestCheckCliEndToEnd:
    """The rule family reaches the CI gate through `dqt check` with no CLI
    change — the expression flows through the rule file like any other."""

    def test_a_mismatch_exits_one(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        from dqt import cli

        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "orders_vs_snapshot",
                            "dimension": "consistency",
                            "severity": "error",
                            "scope": {"table_pattern": "orders"},
                            "expression": "ROW_COUNT_MATCH",
                            "params": {"reference_table": "orders_snapshot"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        database = make_sqlite_db("cli_recon.db", SEEDED)

        monkeypatched_argv = [
            "dqt",
            "check",
            "--dsn",
            f"sqlite:///{database}",
            "--rules",
            str(rules_file),
        ]

        import sys

        original_argv = sys.argv
        sys.argv = monkeypatched_argv
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original_argv

        assert raised.value.code == 1, "a reconciliation mismatch is an error finding"

    def test_a_matching_pair_exits_zero(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        from dqt import cli

        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "orders_vs_copy",
                            "dimension": "consistency",
                            "severity": "error",
                            "scope": {"table_pattern": "orders"},
                            "expression": "ROW_COUNT_MATCH",
                            "params": {"reference_table": "orders_copy"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        database = make_sqlite_db("cli_recon_ok.db", SEEDED)

        import sys

        original_argv = sys.argv
        sys.argv = [
            "dqt",
            "check",
            "--dsn",
            f"sqlite:///{database}",
            "--rules",
            str(rules_file),
        ]
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original_argv

        assert raised.value.code == 0
