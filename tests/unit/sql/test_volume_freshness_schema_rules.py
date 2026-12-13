"""FRESHNESS, ROW_COUNT and SCHEMA_MATCH — the Phase 1.3a verdicts.

Phase 1.3 of the competitive parity roadmap, split honestly in two. This
file holds the three expressions that fit the rule model as it stands:

- ``FRESHNESS`` — is data still arriving? The newest value of a timestamp
  column against ``max_age`` + ``unit``. Soda's freshness check, in DQT's
  dialect-neutral shape: the aggregate rides the table's shared query
  (``MAX`` is an ordinary aggregate, so it costs nothing extra — unlike
  NEW-P's scalar subqueries, a bare aggregate answers even on an empty
  table), and the age is judged in Python because date arithmetic is
  where the dialects disagree.
- ``ROW_COUNT`` — did the load land a plausible number of rows? An
  absolute range (``min``/``max``), not a comparison against another
  table — that is ``ROW_COUNT_MATCH``'s job.
- ``SCHEMA_MATCH`` — do two tables still have the same shape? A pure
  Python comparison of the already-discovered column metadata: no query
  at all, which is why it can answer "the migration dropped a column"
  without touching the data.

``DATE_GAP`` — the fourth roadmap item — is **deferred to 1.3b and
recorded as such** in the parity roadmap: it needs dialect-level date
functions (DATEDIFF / EXTRACT / julianday disagree) and a settled
weekend/holiday gap semantics before it is worth writing. Shipping it
half-right would be the "different-but-plausible answer" this repo
refuses.

Timezone rule, documented and tested: a naive timestamp is read as UTC
(DQT's reference frame — every clock in the package is ``datetime.now(UTC)``);
an aware one is converted. On SQLite, dates are ISO-8601 text (the
convention of this repo's own seeds); unparseable text is an error issue,
not a silent pass.

The dimensions used throughout are inside the closed set
(completeness, validity, uniqueness, consistency, referential_integrity,
timeliness) — NEW-Q taught what an outside-set dimension costs.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str,
    dimension: str,
) -> RuleConfig:
    """Build a table-scoped rule.

    Args:
        expression: The rule expression.
        params: Its parameters.
        table: The target table pattern.
        dimension: A dimension from the closed set.

    Returns:
        The rule.

    Example:
        rule = _rule("ROW_COUNT", {"min": 1}, table="people",
                     dimension="completeness")
    """
    return RuleConfig(
        name=f"{expression.lower()}_{table}",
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
    script: str,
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
        issues, runs = _run(make_sqlite_db, "a.db", [rule], SCRIPT)
    """
    db_file = make_sqlite_db(name, script)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
    return apply_rules("run-1", config, rules, discover_schema(config))


def _iso(moment: datetime) -> str:
    """Format a datetime as the ISO text SQLite columns hold.

    Args:
        moment: The moment to format; naive values are read as UTC.

    Returns:
        An ISO-8601 string with a space separator, matching the convention
        of this repo's other seeds.

    Example:
        text = _iso(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).replace(tzinfo=None).isoformat(sep=" ")


NOW = datetime.now(UTC)


def _freshness_script(fresh_iso: str) -> str:
    """Build the freshness fixture around one freshly-computed timestamp.

    Args:
        fresh_iso: The ISO text for a value one hour old.

    Returns:
        A seed script with fresh, stale, empty, junk and blob tables.

    Example:
        script = _freshness_script(_iso(NOW - timedelta(hours=1)))
    """
    stale = _iso(NOW - timedelta(days=2000))
    return f"""
        CREATE TABLE fresh_events (id INTEGER PRIMARY KEY, occurred_at TEXT);
        INSERT INTO fresh_events (id, occurred_at) VALUES (1, '{fresh_iso}');
        CREATE TABLE stale_events (id INTEGER PRIMARY KEY, occurred_at TEXT);
        INSERT INTO stale_events (id, occurred_at) VALUES (1, '{stale}');
        CREATE TABLE empty_events (id INTEGER PRIMARY KEY, occurred_at TEXT);
        CREATE TABLE junk_events (id INTEGER PRIMARY KEY, occurred_at TEXT);
        INSERT INTO junk_events (id, occurred_at) VALUES (1, 'not-a-date');
        CREATE TABLE blob_events (id INTEGER PRIMARY KEY, payload BLOB);
    """


class TestFreshness:
    """Is data still arriving? MAX of the column against max_age + unit."""

    def _fresh(self, hours: float) -> str:
        return _iso(NOW - timedelta(hours=hours))

    def test_fresh_data_passes(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        script = _freshness_script(self._fresh(1))
        issues, runs = _run(
            make_sqlite_db,
            "fr_pass.db",
            [
                _rule(
                    "FRESHNESS",
                    {"column": "occurred_at", "max_age": 24, "unit": "hour"},
                    table="fresh_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert issues == []
        assert runs[0].targets_checked == 1

    def test_stale_data_fails_with_the_numbers(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        script = _freshness_script(self._fresh(1))
        issues, _ = _run(
            make_sqlite_db,
            "fr_fail.db",
            [
                _rule(
                    "FRESHNESS",
                    {"column": "occurred_at", "max_age": 1, "unit": "day"},
                    table="stale_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["max_age"] == 1
        assert evidence["unit"] == "day"
        # 2000 days old, hand-set in the fixture: the age must be in the
        # right order of magnitude, and the newest value must be quoted.
        assert evidence["age_seconds"] > 2000 * 86400
        assert isinstance(evidence["newest_value"], str)

    @pytest.mark.parametrize(
        ("max_age", "unit", "passes"),
        [
            (30, "minute", False),  # one hour old > 30 minutes
            (90, "minute", True),  # one hour old <= 90 minutes
            (2, "hour", True),  # one hour old <= 2 hours
        ],
    )
    def test_the_units_convert(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        max_age: float,
        unit: str,
        passes: bool,
    ) -> None:
        script = _freshness_script(self._fresh(1))
        issues, _ = _run(
            make_sqlite_db,
            f"fr_unit_{unit}_{max_age}.db",
            [
                _rule(
                    "FRESHNESS",
                    {"column": "occurred_at", "max_age": max_age, "unit": unit},
                    table="fresh_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert (issues == []) is passes

    def test_an_empty_table_is_a_finding_not_a_crash(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """MAX over zero rows is NULL. For a table that should be receiving
        data, "no values at all" is the finding, not a missing verdict."""
        script = _freshness_script(self._fresh(1))
        issues, runs = _run(
            make_sqlite_db,
            "fr_empty.db",
            [
                _rule(
                    "FRESHNESS",
                    {"column": "occurred_at", "max_age": 1, "unit": "day"},
                    table="empty_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert len(issues) == 1
        assert runs[0].targets_error == 0
        assert "no timestamp" in issues[0].message.lower()

    def test_unparseable_text_is_an_error_issue(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        script = _freshness_script(self._fresh(1))
        issues, runs = _run(
            make_sqlite_db,
            "fr_junk.db",
            [
                _rule(
                    "FRESHNESS",
                    {"column": "occurred_at", "max_age": 1, "unit": "day"},
                    table="junk_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        # The query ran; the *value* could not be judged. The engine counts
        # that as a failed target (a decode-time issue), not an errored one
        # (a compile or query failure) — the severity on the issue carries
        # the "this could not be judged" half.
        assert runs[0].targets_failed == 1
        assert runs[0].targets_error == 0

    def test_a_blob_column_is_refused_by_the_gate(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """BLOB is unordered on SQLite: the dialect refuses MAX over it and
        the rule says so, instead of comparing bytes against a clock."""
        script = _freshness_script(self._fresh(1))
        issues, runs = _run(
            make_sqlite_db,
            "fr_blob.db",
            [
                _rule(
                    "FRESHNESS",
                    {"column": "payload", "max_age": 1, "unit": "day"},
                    table="blob_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1

    @pytest.mark.parametrize(
        "params",
        [
            {"column": "occurred_at", "unit": "day"},  # no max_age
            {"column": "occurred_at", "max_age": 1},  # no unit
            {"column": "occurred_at", "max_age": 1, "unit": "week"},  # bad unit
            {"column": "occurred_at", "max_age": -1, "unit": "day"},  # negative
            {"column": "occurred_at", "max_age": True, "unit": "day"},  # bool
            {"max_age": 1, "unit": "day"},  # no column
        ],
    )
    def test_bad_parameters_are_error_issues(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        params: dict[str, Any],
    ) -> None:
        script = _freshness_script(self._fresh(1))
        issues, runs = _run(
            make_sqlite_db,
            "fr_badparams.db",
            [
                _rule(
                    "FRESHNESS",
                    params,
                    table="fresh_events",
                    dimension="timeliness",
                )
            ],
            script,
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1


PEOPLE_SEED = """
    CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT);
    INSERT INTO people (id, name) VALUES (1, 'a'), (2, 'b'), (3, 'c');
    CREATE TABLE empty_people (id INTEGER PRIMARY KEY, name TEXT);
"""


class TestRowCount:
    """Did the load land a plausible number of rows? An absolute range."""

    def test_a_count_inside_the_range_passes(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "rc_pass.db",
            [
                _rule(
                    "ROW_COUNT",
                    {"min": 1, "max": 5},
                    table="people",
                    dimension="completeness",
                )
            ],
            PEOPLE_SEED,
        )
        assert issues == []
        assert runs[0].targets_checked == 1

    def test_a_count_below_the_min_fails_with_the_numbers(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "rc_low.db",
            [
                _rule(
                    "ROW_COUNT",
                    {"min": 4},
                    table="people",
                    dimension="completeness",
                )
            ],
            PEOPLE_SEED,
        )
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["row_count"] == 3
        assert evidence["min"] == 4

    def test_a_count_above_the_max_fails(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "rc_high.db",
            [
                _rule(
                    "ROW_COUNT",
                    {"max": 2},
                    table="people",
                    dimension="completeness",
                )
            ],
            PEOPLE_SEED,
        )
        assert len(issues) == 1
        assert issues[0].evidence["row_count"] == 3

    def test_an_empty_table_against_a_min_fails(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The load produced nothing — the single most important volume
        finding, and a bare COUNT answers it on an empty table (no NEW-P
        shape here: COUNT(*) is an ordinary aggregate)."""
        issues, runs = _run(
            make_sqlite_db,
            "rc_empty.db",
            [
                _rule(
                    "ROW_COUNT",
                    {"min": 1},
                    table="empty_people",
                    dimension="completeness",
                )
            ],
            PEOPLE_SEED,
        )
        assert len(issues) == 1
        assert issues[0].evidence["row_count"] == 0
        assert runs[0].targets_error == 0

    @pytest.mark.parametrize(
        "params",
        [
            {},  # no bounds: checks nothing
            {"min": -1},  # negative
            {"min": 5, "max": 2},  # inverted
            # A bool min/max is NOT listed: RuleConfig's params validator
            # (range_bounds_must_be_numeric) rejects it before any rule is
            # built, so the compiler's own bool check is defence in depth
            # behind a gate that is already held by test_config_loader.
        ],
    )
    def test_bad_bounds_are_error_issues(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        params: dict[str, Any],
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "rc_badbounds.db",
            [
                _rule(
                    "ROW_COUNT",
                    params,
                    table="people",
                    dimension="completeness",
                )
            ],
            PEOPLE_SEED,
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1


SCHEMA_SEED = """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        amount REAL,
        status TEXT
    );
    CREATE TABLE orders_snapshot (
        id INTEGER,
        amount REAL,
        status TEXT
    );
    CREATE TABLE orders_extra (
        id INTEGER,
        amount REAL,
        status TEXT,
        extra_col TEXT
    );
    CREATE TABLE orders_typed (
        id INTEGER,
        amount VARCHAR(100),
        status TEXT
    );
    CREATE TABLE orders_missing (
        id INTEGER,
        status TEXT
    );
    CREATE TABLE orders_wider_types (
        id INTEGER,
        amount VARCHAR(50),
        status TEXT
    );
"""


class TestSchemaMatch:
    """Do two tables still have the same shape? No query is involved."""

    def test_identical_shapes_pass(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "sm_pass.db",
            [
                _rule(
                    "SCHEMA_MATCH",
                    {"reference_table": "orders_snapshot"},
                    table="orders",
                    dimension="consistency",
                )
            ],
            SCHEMA_SEED,
        )
        assert issues == []
        assert runs[0].targets_checked == 1

    def test_type_modifiers_are_ignored(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """VARCHAR(100) vs VARCHAR(50): the leading type token is what v1
        compares — lengths and precisions differ between environments
        without meaning a different column."""
        issues, _ = _run(
            make_sqlite_db,
            "sm_modifiers.db",
            [
                _rule(
                    "SCHEMA_MATCH",
                    {"reference_table": "orders_wider_types"},
                    table="orders_typed",
                    dimension="consistency",
                )
            ],
            SCHEMA_SEED,
        )
        assert issues == []

    def test_a_missing_column_is_the_headline_finding(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The migration dropped a column: the target (orders_missing) is
        the one with less than the reference (orders). "Missing" is always
        relative to the reference — the direction the docstring states."""
        issues, _ = _run(
            make_sqlite_db,
            "sm_missing.db",
            [
                _rule(
                    "SCHEMA_MATCH",
                    {"reference_table": "orders"},
                    table="orders_missing",
                    dimension="consistency",
                )
            ],
            SCHEMA_SEED,
        )
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert "amount" in evidence["missing_columns"]
        assert evidence["missing_count"] == 1

    def test_an_extra_column_is_reported(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """Extra is the target holding columns the reference does not —
        here the target is the wider table."""
        issues, _ = _run(
            make_sqlite_db,
            "sm_extra.db",
            [
                _rule(
                    "SCHEMA_MATCH",
                    {"reference_table": "orders"},
                    table="orders_extra",
                    dimension="consistency",
                )
            ],
            SCHEMA_SEED,
        )
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert "extra_col" in evidence["extra_columns"]

    def test_a_type_mismatch_names_both_sides(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "sm_type.db",
            [
                _rule(
                    "SCHEMA_MATCH",
                    {"reference_table": "orders_typed"},
                    table="orders",
                    dimension="consistency",
                )
            ],
            SCHEMA_SEED,
        )
        assert len(issues) == 1
        mismatches = issues[0].evidence["type_mismatches"]
        assert len(mismatches) == 1
        assert mismatches[0]["column"] == "amount"
        assert mismatches[0]["target_type"] == "REAL"
        assert mismatches[0]["reference_type"] == "VARCHAR(100)"

    def test_an_undiscovered_reference_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Unlike the reconciliation rules — where the database reports a
        missing reference — SCHEMA_MATCH can see the whole discovered
        catalogue at compile time, so a typo is caught before any query."""
        issues, runs = _run(
            make_sqlite_db,
            "sm_ghost.db",
            [
                _rule(
                    "SCHEMA_MATCH",
                    {"reference_table": "no_such_table"},
                    table="orders",
                    dimension="consistency",
                )
            ],
            SCHEMA_SEED,
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1


class TestCheckCliEndToEnd:
    """The expressions reach `dqt check` with no CLI change."""

    def test_a_volume_violation_exits_one(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        import json
        import sys

        from dqt import cli

        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "people_volume",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "people"},
                            "expression": "ROW_COUNT",
                            "params": {"min": 99},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        database = make_sqlite_db("cli_volume.db", PEOPLE_SEED)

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

        assert raised.value.code == 1
