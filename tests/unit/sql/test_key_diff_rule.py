"""KEY_DIFF: key-based table comparison (parity task DQT-10).

``KEY_DIFF`` compares a target table against a same-connection reference
table on ``params.key_columns`` and optional ``params.compare_columns``, and
counts three disjoint categories inside SQL — at most two set-based queries:

* ``missing_in_target_count`` — keys in reference, absent in target;
* ``extra_in_target_count`` — keys in target, absent in reference;
* ``value_mismatch_count`` — keys present in both where any compare column
  differs, via the portable NULL-safe inequality (never ``IS DISTINCT FROM``,
  which SQL Server < 2022 lacks).

Duplicate keys on either side are detected and reported as a loud finding
rather than silently multiplying rows in the join. ``thresholds`` tier the
total discrepancy count; ``sample_rows`` adds one bounded ``LIMIT 5`` sample
query.

The seed below is hand-counted for every assertion. ``key_columns=[id]``,
``compare_columns=[name, email, city]``:

    target_customers:                 reference_customers:
      (1, 'Alice', 'a@x.com', NULL)     (1, 'Alice', 'a@x.com', NULL)
      (2, 'Bob',   NULL,      'Shiraz') (2, 'Bob',   'b@x.com', 'Shiraz')
      (3, 'Carol', 'c@x.com', 'Tehran') (4, 'Dave',  'd@x.com', 'Tabriz')

* missing_in_target: id 4 -> 1
* extra_in_target:   id 3 -> 1
* value_mismatch:    id 1 agrees (city NULL-vs-NULL); id 2 differs (email
  NULL-vs-'b@x.com', a NULL-vs-value mismatch) -> 1
* total discrepancy: 1 + 1 + 1 = 3
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope, RuleThresholds
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SEED = """
    CREATE TABLE target_customers (id INTEGER PRIMARY KEY, name TEXT, email TEXT, city TEXT);
    INSERT INTO target_customers (id, name, email, city) VALUES
        (1, 'Alice', 'a@x.com', NULL),
        (2, 'Bob', NULL, 'Shiraz'),
        (3, 'Carol', 'c@x.com', 'Tehran');
    CREATE TABLE reference_customers (id INTEGER PRIMARY KEY, name TEXT, email TEXT, city TEXT);
    INSERT INTO reference_customers (id, name, email, city) VALUES
        (1, 'Alice', 'a@x.com', NULL),
        (2, 'Bob', 'b@x.com', 'Shiraz'),
        (4, 'Dave', 'd@x.com', 'Tabriz');
"""

#: Duplicate keys on the target side (id 1 twice): the guard must fire.
DUPLICATE_SEED = """
    CREATE TABLE target_customers (id INTEGER, name TEXT);
    INSERT INTO target_customers (id, name) VALUES (1, 'A'), (1, 'B'), (2, 'C');
    CREATE TABLE reference_customers (id INTEGER, name TEXT);
    INSERT INTO reference_customers (id, name) VALUES (1, 'A'), (2, 'C');
"""

EMPTY_SEED = """
    CREATE TABLE target_customers (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE reference_customers (id INTEGER PRIMARY KEY, name TEXT);
"""


def _rule(
    params: dict[str, Any],
    *,
    table: str = "target_customers",
    thresholds: RuleThresholds | None = None,
) -> RuleConfig:
    """Build a KEY_DIFF rule.

    Args:
        params: The rule's params (key_columns, reference_table, …).
        table: The target table pattern.
        thresholds: Optional ladder.

    Returns:
        The rule.

    Example:
        rule = _rule({"key_columns": ["id"], "reference_table": "reference_customers"})
    """
    return RuleConfig(
        name="key_diff",
        dimension="consistency",
        severity="error",
        scope=RuleScope(table_pattern=table),
        expression="KEY_DIFF",
        params=params,
        thresholds=thresholds,
    )


def _apply(
    make_sqlite_db: Callable[[str, str], Path], rules: list[RuleConfig], script: str = SEED
) -> list[Any]:
    """Evaluate KEY_DIFF rules against a seeded database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        rules: The rules to evaluate.
        script: The seed script.

    Returns:
        The issues the engine produced.

    Example:
        issues = _apply(make_sqlite_db, [rule])
    """
    db = make_sqlite_db("keydiff.db", script)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db}")
    issues, _ = apply_rules(
        run_id="run-dqt10",
        connection_config=config,
        rules=rules,
        discovered_tables=discover_schema(config),
    )
    return issues


KEYS = {"key_columns": ["id"], "reference_table": "reference_customers"}
COMPARE = {**KEYS, "compare_columns": ["name", "email", "city"]}


class TestKeyDiffCounts:
    """The three categories, hand-counted from the seed."""

    def test_the_hand_counted_discrepancy(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        rule = _rule(COMPARE)
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["missing_in_target_count"] == 1
        assert evidence["extra_in_target_count"] == 1
        assert evidence["value_mismatch_count"] == 1
        assert evidence["total_discrepancy"] == 3
        assert evidence["key_columns"] == ["id"]
        assert evidence["compare_columns"] == ["name", "email", "city"]

    def test_null_vs_value_is_a_mismatch(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """id 2: target email NULL vs reference 'b@x.com' — a mismatch, not
        an agreement. (Covered by the count above; pinned here explicitly.)"""
        rule = _rule(COMPARE)
        evidence = _apply(make_sqlite_db, [rule])[0].evidence

        assert evidence["value_mismatch_count"] == 1

    def test_null_vs_null_agrees(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """id 1: city NULL on both sides — agreement, not a mismatch. If
        NULL-vs-NULL counted, value_mismatch would be 2, not 1."""
        rule = _rule(COMPARE)
        evidence = _apply(make_sqlite_db, [rule])[0].evidence

        assert evidence["value_mismatch_count"] == 1

    def test_keys_only_without_compare_columns(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No compare_columns: only key presence is compared."""
        rule = _rule(KEYS)
        evidence = _apply(make_sqlite_db, [rule])[0].evidence

        assert evidence["missing_in_target_count"] == 1
        assert evidence["extra_in_target_count"] == 1
        assert evidence["value_mismatch_count"] == 0
        assert evidence["total_discrepancy"] == 2

    def test_a_bare_string_compare_column_is_coerced(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """compare_columns written as a bare string is treated as one column."""
        rule = _rule(
            {
                "key_columns": ["id"],
                "reference_table": "reference_customers",
                "compare_columns": "name",
            }
        )
        evidence = _apply(make_sqlite_db, [rule])[0].evidence

        # The evidence key is present (a count issue, not an evaluation
        # error), so the bare string was coerced to a one-column list; names
        # match on both common keys, so only key presence differs.
        assert evidence["value_mismatch_count"] == 0
        assert evidence["total_discrepancy"] == 2

    def test_identical_tables_agree(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """A reference identical to the target: no discrepancy, no issue."""
        script = """
            CREATE TABLE target_customers (id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO target_customers VALUES (1, 'A'), (2, 'B');
            CREATE TABLE reference_customers (id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO reference_customers VALUES (1, 'A'), (2, 'B');
        """
        rule = _rule(
            {
                "key_columns": ["id"],
                "compare_columns": ["name"],
                "reference_table": "reference_customers",
            }
        )

        assert _apply(make_sqlite_db, [rule], script) == []

    def test_empty_tables_agree(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """Two empty tables reconcile to agreement, not an error (NEW-P)."""
        rule = _rule({**KEYS, "compare_columns": ["name"]})

        assert _apply(make_sqlite_db, [rule], EMPTY_SEED) == []


class TestKeyDiffDuplicateGuard:
    """Duplicate keys are a loud finding, not silently multiplied rows."""

    def test_duplicate_keys_are_reported_loudly(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """target_customers has id 1 twice: the comparison is unreliable and
        the counts are suppressed in favour of the finding."""
        rule = _rule({"key_columns": ["id"], "reference_table": "reference_customers"})
        issues = _apply(make_sqlite_db, [rule], DUPLICATE_SEED)

        assert len(issues) == 1
        issue = issues[0]
        assert "duplicate" in issue.message.lower()
        assert issue.evidence["duplicate_key_groups"] >= 1
        # The unreliable counts are not reported alongside the finding.
        assert "missing_in_target_count" not in issue.evidence


class TestKeyDiffThresholds:
    """The ladder tiers the total discrepancy count."""

    def test_a_warn_tier_reports_at_warning(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule(COMPARE, thresholds=RuleThresholds(warn_at=2, fail_at=10))
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_below_both_bounds_reports_nothing(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule(COMPARE, thresholds=RuleThresholds(warn_at=10, fail_at=20))

        assert _apply(make_sqlite_db, [rule]) == []


class TestKeyDiffSampleRows:
    """sample_rows adds one bounded query; the sample is small."""

    def test_the_sample_is_attached_and_bounded(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule({**COMPARE, "sample_rows": True})
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        sample = issues[0].evidence["sample_rows"]
        assert len(sample) <= 5
        assert all("dqt_category" in row for row in sample)

    def test_sample_without_compare_columns_lists_only_the_key_categories(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No compare_columns: the sample carries only missing/extra keys."""
        rule = _rule(
            {
                "key_columns": ["id"],
                "reference_table": "reference_customers",
                "sample_rows": True,
            }
        )
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        sample = issues[0].evidence["sample_rows"]
        categories = {row["dqt_category"] for row in sample}
        assert categories <= {"missing_in_target", "extra_in_target"}


class TestKeyDiffRefusals:
    """Misconfiguration is named, never silent."""

    def test_a_missing_reference_table_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule({"key_columns": ["id"]})
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        assert "reference_table" in issues[0].message
        assert issues[0].severity == "error"

    def test_an_unknown_key_column_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule({**KEYS, "key_columns": ["nope"]})
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        assert "nope" in issues[0].message
        assert issues[0].severity == "error"

    def test_an_unknown_compare_column_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule({**COMPARE, "compare_columns": ["ghost"]})
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        assert "ghost" in issues[0].message

    def test_missing_key_columns_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule({"reference_table": "reference_customers"})
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        assert "key_columns" in issues[0].message

    def test_an_empty_compare_columns_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule(
            {
                "key_columns": ["id"],
                "reference_table": "reference_customers",
                "compare_columns": [],
            }
        )
        issues = _apply(make_sqlite_db, [rule])

        assert len(issues) == 1
        assert "non-empty list" in issues[0].message
        assert issues[0].severity == "error"
