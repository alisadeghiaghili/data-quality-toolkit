"""DATE_GAP — parity 1.3b: coverage continuity as a rule expression.

The settled semantics (recorded in the parity roadmap, approved by the
owner 2026-12-15 — "بساز"):

* A gap is a **missing business day** inside the inclusive span
  ``[MIN(column), MAX(column)]`` — not a calendar gap. A table that lands
  only on business days must not report weekend noise.
* ``params.exclude_weekends`` (bool) drops Saturday and Sunday from the
  business-day count; ``params.exclude_dates`` (a bounded list of strict
  ISO-8601 ``YYYY-MM-DD`` strings) drops named holidays. Entries outside
  the span are ignored at walk time.
* The day **set** is fetched, not counted: the exclusion arithmetic must
  know which excluded days also carry rows (a weekend-loaded table), and
  count-only semantics would report the "plausible-but-different answer"
  the roadmap rejects. The fetch is one bounded statement — DISTINCT with
  the dialect's own limit syntax, capped at span-cap + 1 rows.
* DATE columns only, asked per dialect: PostgreSQL and SQL Server have a
  true ``date`` type and refuse everything else by name (TIMESTAMP
  included — day truncation is a settled decision, not a v1 guess).
  SQLite has no true date type, so its gate is the FRESHNESS one
  (orderable types) and ISO text is this repo's date convention; a
  timestamp-shaped literal's day is its calendar day as stored, never
  timezone-shifted.
* An empty table or an all-NULL column is a **finding**, not an error
  (FRESHNESS precedent): coverage cannot be judged.
* The walk is capped: a span beyond ``_DATE_GAP_MAX_SPAN_DAYS`` is
  refused by name rather than walked, and a fetch that returns more
  distinct dates than the cap is refused the same way.
* The verdict is count-based: ``missing_business_days`` joins the
  RuleThresholds ladder, and percent bounds are percentages of the
  business days in the span — the denominator exists here, unlike the
  table-level count checks that refuse percents for having none.

Hand-derived ground truth for the main seed (read off the INSERT below):

    Span 2026-05-01 (Fri) .. 2026-05-15 (Fri) = 15 days.
    Weekends inside: 05-02, 05-03, 05-09, 05-10  (4 days).
    Business days: 11.
    Rows present: 01, 04, 06, 07, 08, 11, 13, 14, 15 (business, 9)
                  + 09 (Sat — a weekend that HAS data).  = 10 rows.
    No exclusions:      missing = 15 - 10 = 5 -> {02, 03, 05, 10, 12}.
    exclude_weekends:   missing = 11 business - 9 present-business = 2 -> {05, 12}.
    + exclude_dates=[05-12]: business 10, present-business 9 -> missing 1 -> {05}.
    The Saturday row (05-09) is present AND excluded: it counts as neither
    missing nor a business day — both directions of the exclusion algebra.

Every expected count below is derived from that table, not from anything
DQT reports.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope, RuleThresholds
from dqt.sql import rules as rules_module
from dqt.sql.rules import _parse_date_gap_value, apply_rules
from dqt.sql.schema_discovery import discover_schema

SEEDED = """
    CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
    INSERT INTO daily_events (id, day) VALUES
        (1,  '2026-05-01'),
        (2,  '2026-05-04'),
        (3,  '2026-05-06'),
        (4,  '2026-05-07'),
        (5,  '2026-05-08'),
        (6,  '2026-05-11'),
        (7,  '2026-05-13'),
        (8,  '2026-05-14'),
        (9,  '2026-05-15'),
        (10, '2026-05-09');
"""

EMPTY_SEEDED = """
    CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
"""

ALL_NULL_SEEDED = """
    CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
    INSERT INTO daily_events (id, day) VALUES (1, NULL), (2, NULL);
"""

JUNK_SEEDED = """
    CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
    INSERT INTO daily_events (id, day) VALUES (1, 'not-a-date');
"""

TIMESTAMP_SEEDED = """
    CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TIMESTAMP);
    INSERT INTO daily_events (id, day) VALUES
        (1, '2026-05-01T08:00:00'),
        (2, '2026-05-15T18:30:00');
"""

BLOB_SEEDED = """
    CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day BLOB);
    INSERT INTO daily_events (id, day) VALUES (1, X'00');
"""


def _rule(name: str, thresholds: RuleThresholds | None = None, **params: Any) -> RuleConfig:
    """Build a DATE_GAP rule over ``daily_events``.

    Args:
        name: Rule name.
        thresholds: The rule's threshold ladder — a top-level RuleConfig
            field, not a param, so it gets its own keyword here.
        **params: The rule's parameters (``column`` plus the exclusion knobs).

    Returns:
        A RuleConfig at table scope.

    Example:
        rule = _rule("coverage", column="day", exclude_weekends=True)
    """
    params.setdefault("column", "day")
    return RuleConfig(
        name=name,
        dimension="timeliness",
        severity="error",
        scope=RuleScope(table_pattern="daily_events"),
        expression="DATE_GAP",
        params=params,
        thresholds=thresholds,
    )


def _run(
    make_sqlite_db: Callable[[str, str], Path],
    script: str,
    db_name: str,
    rule: RuleConfig,
) -> tuple[list[Any], list[Any]]:
    """Evaluate one DATE_GAP rule against a seeded database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        script: The seed script.
        db_name: Distinct database filename.
        rule: The rule to evaluate.

    Returns:
        The issues and the per-rule summaries.

    Example:
        issues, runs = _run(make_sqlite_db, SEEDED, "a.db", rule)
    """
    db_file = make_sqlite_db(db_name, script)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
    return apply_rules("run-1", config, [rule], discover_schema(config))


class TestGapVerdicts:
    """The settled semantics, hand-derived from the module docstring."""

    def test_no_exclusions_counts_calendar_gaps(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """15-day span, 10 rows present: five missing days, weekends included."""
        issues, runs = _run(make_sqlite_db, SEEDED, "gap-cal.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert runs[0].targets_checked == 1  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        evidence = issues[0].evidence  # type: ignore[attr-defined]
        assert evidence["span_days"] == 15
        assert evidence["present_days"] == 10
        assert evidence["excluded_days"] == 0
        assert evidence["missing_business_days"] == 5
        assert evidence["missing_preview"] == [
            "2026-05-02",
            "2026-05-03",
            "2026-05-05",
            "2026-05-10",
            "2026-05-12",
        ]

    def test_exclude_weekends_leaves_the_two_business_gaps(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The core case: business days only, and the Saturday row that HAS
        data is present AND excluded — it counts as neither missing nor a
        business day."""
        issues, runs = _run(
            make_sqlite_db, SEEDED, "gap-wk.db", _rule("coverage", exclude_weekends=True)
        )

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        evidence = issues[0].evidence  # type: ignore[attr-defined]
        assert evidence["span_days"] == 15
        assert evidence["present_days"] == 10
        assert evidence["excluded_days"] == 4  # the four weekend days in span
        assert evidence["missing_business_days"] == 2
        assert evidence["missing_preview"] == ["2026-05-05", "2026-05-12"]

    def test_exclude_dates_removes_a_missing_holiday(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """05-12 is a Tuesday with no row; declared a holiday, it stops
        being missing. 05-05 remains."""
        issues, _ = _run(
            make_sqlite_db,
            SEEDED,
            "gap-hol.db",
            _rule("coverage", exclude_weekends=True, exclude_dates=["2026-05-12"]),
        )

        assert len(issues) == 1  # type: ignore[attr-defined]
        evidence = issues[0].evidence  # type: ignore[attr-defined]
        assert evidence["excluded_days"] == 5  # 4 weekend + 1 holiday
        assert evidence["missing_business_days"] == 1
        assert evidence["missing_preview"] == ["2026-05-05"]

    def test_a_holiday_that_carries_data_changes_nothing(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """05-13 HAS a row; declaring it a holiday must not invent a gap.
        The missing set stays {05, 12} — exclusion of a present day is a
        no-op on the verdict, which is the algebra the set-fetch exists to
        get right."""
        issues, _ = _run(
            make_sqlite_db,
            SEEDED,
            "gap-hol2.db",
            _rule("coverage", exclude_weekends=True, exclude_dates=["2026-05-13"]),
        )

        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].evidence["missing_preview"] == [  # type: ignore[attr-defined]
            "2026-05-05",
            "2026-05-12",
        ]

    def test_a_complete_span_is_a_clean_pass(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Every business day present, weekends empty: no issue at all.
        Hand-derived: business days 01,04,05,06,07,08,11,12,13,14,15 —
        the seed below carries all eleven."""
        complete = """
            CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
            INSERT INTO daily_events (id, day) VALUES
                (1, '2026-05-01'), (2, '2026-05-04'), (3, '2026-05-05'),
                (4, '2026-05-06'), (5, '2026-05-07'), (6, '2026-05-08'),
                (7, '2026-05-11'), (8, '2026-05-12'), (9, '2026-05-13'),
                (10, '2026-05-14'), (11, '2026-05-15');
        """
        issues, runs = _run(
            make_sqlite_db,
            complete,
            "gap-clean.db",
            _rule("coverage", exclude_weekends=True),
        )

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert issues == []

    def test_the_preview_is_bounded_and_the_total_exact(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Hand-derived: span 2026-05-01 .. 2026-05-20 = 20 days, two rows
        present -> 18 missing. The evidence previews ten and says "+8
        more" — the count is exact, the list is bounded by the standing
        rule that evidence never materialises the whole set."""
        sparse = """
            CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
            INSERT INTO daily_events (id, day) VALUES
                (1, '2026-05-01'), (2, '2026-05-20');
        """
        issues, runs = _run(make_sqlite_db, sparse, "gap-sparse.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        evidence = issues[0].evidence  # type: ignore[attr-defined]
        assert evidence["missing_business_days"] == 18
        assert evidence["missing_preview"] == [
            "2026-05-02",
            "2026-05-03",
            "2026-05-04",
            "2026-05-05",
            "2026-05-06",
            "2026-05-07",
            "2026-05-08",
            "2026-05-09",
            "2026-05-10",
            "2026-05-11",
        ]
        assert "+8 more" in issues[0].message  # type: ignore[attr-defined]


class TestEmptyAndJunk:
    """The FRESHNESS precedents, applied to coverage."""

    def test_an_empty_table_is_a_finding(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        issues, runs = _run(make_sqlite_db, EMPTY_SEEDED, "gap-empty.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "error"  # type: ignore[attr-defined]
        assert "no date values" in issues[0].message  # type: ignore[attr-defined]

    def test_an_all_null_column_is_the_same_finding(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, runs = _run(make_sqlite_db, ALL_NULL_SEEDED, "gap-nulls.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert "no date values" in issues[0].message  # type: ignore[attr-defined]

    def test_a_junk_value_is_an_error_issue_naming_it(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """'not-a-date' cannot be walked: an error-severity issue naming the
        value, not a silent skip and not a crash (FRESHNESS's junk_events
        precedent — verdict-returned errors count as failed targets)."""
        issues, runs = _run(make_sqlite_db, JUNK_SEEDED, "gap-junk.db", _rule("coverage"))

        assert runs[0].targets_failed == 1  # type: ignore[attr-defined]
        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "error"  # type: ignore[attr-defined]
        assert "not-a-date" in issues[0].message  # type: ignore[attr-defined]

    def test_a_timestamp_literal_uses_its_stored_calendar_day(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """SQLite has no true date type: a TIMESTAMP-declared column holding
        ISO timestamps is walked by the literal's calendar day, never
        timezone-shifted (the documented divergence from the strict
        ``date``-only gate on PostgreSQL and SQL Server)."""
        issues, runs = _run(make_sqlite_db, TIMESTAMP_SEEDED, "gap-ts.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        evidence = issues[0].evidence  # type: ignore[attr-defined]
        # Span 05-01..05-15 = 15 days, 2 present, no exclusions: 13 missing.
        assert evidence["span_days"] == 15
        assert evidence["present_days"] == 2
        assert evidence["missing_business_days"] == 13


class TestCaps:
    """The bounded walk refuses rather than grinds."""

    def test_a_span_beyond_the_cap_is_refused_by_name(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(rules_module, "_DATE_GAP_MAX_SPAN_DAYS", 30)
        seeded = """
            CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
            INSERT INTO daily_events (id, day) VALUES
                (1, '2026-01-01'), (2, '2026-02-15');
        """
        issues, runs = _run(make_sqlite_db, seeded, "gap-cap.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "error"  # type: ignore[attr-defined]
        assert "cap" in issues[0].message.lower()  # type: ignore[attr-defined]
        assert "30" in issues[0].message  # type: ignore[attr-defined]

    def test_more_distinct_dates_than_the_cap_is_refused(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """cap=10 → the fetch is LIMIT 11; twelve distinct dates come back
        truncated to eleven, which is the refusal signal (distinct > cap
        guarantees span > cap)."""
        monkeypatch.setattr(rules_module, "_DATE_GAP_MAX_SPAN_DAYS", 10)
        rows = ", ".join(f"({i}, '2026-05-{i:02d}')" for i in range(1, 13))
        seeded = f"""
            CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
            INSERT INTO daily_events (id, day) VALUES {rows};
        """
        issues, runs = _run(make_sqlite_db, seeded, "gap-cap2.db", _rule("coverage"))

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "error"  # type: ignore[attr-defined]
        assert "cap" in issues[0].message.lower()  # type: ignore[attr-defined]


class TestThresholds:
    """The count ladder applies, and percent has a real denominator here."""

    def test_the_warn_tier_retiers_the_verdict(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """missing=2 with warn_at=1, fail_at=5: the warn tier, reported at
        "warning" regardless of the rule's severity."""
        rule = _rule(
            "coverage", exclude_weekends=True, thresholds=RuleThresholds(warn_at=1, fail_at=5)
        )
        issues, runs = _run(make_sqlite_db, SEEDED, "gap-warn.db", rule)

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "warning"  # type: ignore[attr-defined]
        assert issues[0].evidence["threshold_tier"] == "warn"  # type: ignore[attr-defined]

    def test_the_fail_tier_keeps_the_severity_and_names_the_tier(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _rule("coverage", exclude_weekends=True, thresholds=RuleThresholds(fail_at=2))
        issues, _ = _run(make_sqlite_db, SEEDED, "gap-fail.db", rule)

        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "error"  # type: ignore[attr-defined]
        assert issues[0].evidence["threshold_tier"] == "fail"  # type: ignore[attr-defined]

    def test_percent_bounds_are_of_the_business_days(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The denominator EXISTS for DATE_GAP: 2 missing of 11 business
        days is 18.2% — above a 10% warn bound, below a 50% fail bound.
        The table-level count checks refuse percents for having no
        denominator; this one has one, and says so in the message."""
        rule = _rule(
            "coverage",
            exclude_weekends=True,
            thresholds=RuleThresholds(warn_percent_at=10, fail_percent_at=50),
        )
        issues, runs = _run(make_sqlite_db, SEEDED, "gap-pct.db", rule)

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "warning"  # type: ignore[attr-defined]
        assert issues[0].evidence["threshold_tier"] == "warn"  # type: ignore[attr-defined]


class TestRefusals:
    """Everything the rule cannot honestly mean is refused by name."""

    def test_an_unorderable_column_type_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """SQLite's gate is the FRESHNESS one — orderable types only; BLOB
        cannot be walked and is refused at compile time."""
        issues, runs = _run(make_sqlite_db, BLOB_SEEDED, "gap-blob.db", _rule("coverage"))

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].severity == "error"  # type: ignore[attr-defined]
        assert "BLOB" in issues[0].message  # type: ignore[attr-defined]

    def test_persian_digits_in_exclude_dates_are_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """AGENTS.md makes non-ASCII a first-class target — and the honest
        answer here is refusal by name: exclude_dates is the machine
        format (ISO-8601 Gregorian, ASCII digits), and a Persian-digit
        date is refused, not silently misread."""
        issues, runs = _run(
            make_sqlite_db,
            SEEDED,
            "gap-fa.db",
            _rule("coverage", exclude_dates=["۲۰۲۶-۰۵-۰۵"]),
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert "ISO-8601" in issues[0].message  # type: ignore[attr-defined]

    def test_malformed_exclude_dates_are_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        for bad, db in (("2026-5-5", "gap-bad1.db"), ("2026-13-45", "gap-bad2.db")):
            issues, runs = _run(make_sqlite_db, SEEDED, db, _rule("coverage", exclude_dates=[bad]))
            assert runs[0].targets_error == 1, bad  # type: ignore[attr-defined]
            assert "ISO-8601" in issues[0].message, bad  # type: ignore[attr-defined]

    def test_a_non_boolean_exclude_weekends_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, runs = _run(
            make_sqlite_db, SEEDED, "gap-wkb.db", _rule("coverage", exclude_weekends="true")
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]

    def test_sample_rows_are_refused_by_name(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The verdict is about days, not rows — the standing table-level
        refusal, pinned for DATE_GAP."""
        issues, runs = _run(
            make_sqlite_db, SEEDED, "gap-samp.db", _rule("coverage", sample_rows=True)
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert "sample_rows" in issues[0].message  # type: ignore[attr-defined]

    def test_a_filter_is_refused_by_name(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        from dqt.common.models import RuleFilter

        rule = _rule("coverage")
        filtered = rule.model_copy(update={"filter": RuleFilter(column="day", op="is_not_null")})
        issues, runs = _run(make_sqlite_db, SEEDED, "gap-filt.db", filtered)

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert "filter" in issues[0].message.lower()  # type: ignore[attr-defined]

    def test_two_columns_are_refused(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """DATE_GAP walks one column; a list of two names a mistake, not a
        scope (the FRESHNESS precedent, pinned for this expression)."""
        issues, runs = _run(
            make_sqlite_db,
            SEEDED,
            "gap-2col.db",
            _rule("coverage", column=["day", "id"]),
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert "exactly one column" in issues[0].message  # type: ignore[attr-defined]

    def test_a_non_list_exclude_dates_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            SEEDED,
            "gap-dbl.db",
            _rule("coverage", exclude_dates="2026-05-12"),
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert "exclude_dates" in issues[0].message  # type: ignore[attr-defined]

    def test_an_oversized_exclude_dates_list_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """367 entries is a year plus one — past the bound, the config is
        a config no more and the refusal is by name."""
        start = date(2020, 1, 1)
        too_many = [(start + timedelta(days=i)).isoformat() for i in range(367)]
        issues, runs = _run(
            make_sqlite_db,
            SEEDED,
            "gap-huge.db",
            _rule("coverage", exclude_dates=too_many),
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert "exclude_dates" in issues[0].message  # type: ignore[attr-defined]


class TestValueParsing:
    """The driver-shape contract of the walk, branch by branch.

    The live-driver shapes (a real ``date`` from PostgreSQL or SQL Server,
    a ``datetime``) only arrive through the integration suite — which
    skips without a server — so the contract is pinned here directly:
    every shape the fetch can hand the verdict, and the refusal of every
    shape it cannot parse.
    """

    def test_a_datetime_value_uses_its_calendar_day(self) -> None:
        """A timestamp-shaped value's day is its calendar day as stored —
        never timezone-shifted (the documented SQLite divergence)."""
        assert _parse_date_gap_value(datetime(2026, 5, 5, 8, 30)) == date(2026, 5, 5)

    def test_a_date_value_passes_through(self) -> None:
        """What PostgreSQL and SQL Server drivers hand back for a date
        column."""
        assert _parse_date_gap_value(date(2026, 5, 5)) == date(2026, 5, 5)

    def test_iso_text_is_parsed(self) -> None:
        """SQLite's convention: ISO-8601 text, date form or timestamp form."""
        assert _parse_date_gap_value("2026-05-05") == date(2026, 5, 5)
        assert _parse_date_gap_value("2026-05-05T08:00:00") == date(2026, 5, 5)

    def test_values_that_name_no_day_return_none(self) -> None:
        """The caller reports these by name; the walk never guesses."""
        assert _parse_date_gap_value("not-a-date") is None
        assert _parse_date_gap_value(45000) is None
        assert _parse_date_gap_value(None) is None
        assert _parse_date_gap_value(b"2026-05-05") is None


class TestCoexistence:
    """A DATE_GAP check and a column rule on one table both attribute."""

    def test_a_table_rule_and_a_column_rule_both_report(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Hand-derived from SEEDED: no NULLs in ``day`` (all ten rows
        carry a value), so the NOT NULL rule passes silently while the
        DATE_GAP rule reports its two business-day gaps. Zero evaluation
        errors, whichever statements each ran in."""
        db_file = make_sqlite_db("gap-mixed.db", SEEDED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        not_null = RuleConfig(
            name="day_present",
            dimension="completeness",
            severity="error",
            scope=RuleScope(table_pattern="daily_events", column_pattern="day"),
            expression="NOT NULL",
            params={},
        )
        gap = _rule("coverage", exclude_weekends=True)
        issues, runs = apply_rules("run-1", config, [not_null, gap], discover_schema(config))

        by_rule = {issue.rule_name: issue for issue in issues}  # type: ignore[attr-defined]
        assert set(by_rule) == {"coverage"}
        assert by_rule["coverage"].evidence["missing_business_days"] == 2  # type: ignore[attr-defined]
        assert all(run.targets_error == 0 for run in runs)  # type: ignore[attr-defined]


class TestCliEndToEnd:
    """The gate contract, end to end: gaps fail the build, clean coverage
    does not."""

    RULES = """
rules:
  - name: daily_coverage
    dimension: timeliness
    severity: error
    scope: {table_pattern: "daily_events"}
    expression: DATE_GAP
    params: {column: day, exclude_weekends: true}
"""

    def test_check_exits_one_on_missing_business_days(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dqt.cli import main

        db_file = make_sqlite_db("cli-gap.db", SEEDED)
        rules_file = tmp_path / "rules.yaml"
        rules_file.write_text(self.RULES, encoding="utf-8")
        monkeypatch.setattr(
            "sys.argv",
            ["dqt", "check", "--dsn", f"sqlite:///{db_file}", "--rules", str(rules_file)],
        )

        with pytest.raises(SystemExit) as raised:
            main()

        assert raised.value.code == 1

    def test_check_exits_zero_on_complete_coverage(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dqt.cli import main

        complete = """
            CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
            INSERT INTO daily_events (id, day) VALUES
                (1, '2026-05-01'), (2, '2026-05-04'), (3, '2026-05-05'),
                (4, '2026-05-06'), (5, '2026-05-07'), (6, '2026-05-08'),
                (7, '2026-05-11'), (8, '2026-05-12'), (9, '2026-05-13'),
                (10, '2026-05-14'), (11, '2026-05-15');
        """
        db_file = make_sqlite_db("cli-clean.db", complete)
        rules_file = tmp_path / "rules-clean.yaml"
        rules_file.write_text(self.RULES, encoding="utf-8")
        monkeypatch.setattr(
            "sys.argv",
            ["dqt", "check", "--dsn", f"sqlite:///{db_file}", "--rules", str(rules_file)],
        )

        with pytest.raises(SystemExit) as raised:
            main()

        assert raised.value.code == 0
