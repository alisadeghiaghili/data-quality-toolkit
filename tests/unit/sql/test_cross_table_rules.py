"""TEMPORAL_WINDOW and PARENT_COVERAGE: the cross-table pair (DQT-06).

``TEMPORAL_WINDOW`` asserts a child table's ``event_column`` falls within
the parent's ``[start_column, end_column]`` -- either bound optional, and
a NULL upper bound is an OPEN interval (the living person whose
``death_date IS NULL`` must not have every event violate the rule).
``PARENT_COVERAGE`` asserts every row of the target (parent) table has at
least ``min_children`` matching rows in ``child_table``.

Both validate every table and column name against the discovered schema,
quote through the live dialect, bind ``min_children`` as a parameter, and
answer on empty tables (a bare aggregate returns one row even with no
rows -- the NEW-P lesson the reconciliation compiler took). Composite
keys are matched whole. Orphans are excluded from TEMPORAL_WINDOW's
inner join: FOREIGN_KEY owns orphans, and counting them here would make
two rules answer one question.

Hand-counted seeds:

``lives`` / ``events`` (TEMPORAL_WINDOW, target = events)::

    lives: (1, '1990-01-01', '2020-06-15', 10),
           (2, '1985-05-20', NULL,         10),   <- living: open upper bound
           (3, '2000-11-30', '2001-01-01', 20),   <- narrow window
           (4, NULL,         '2010-01-01', 30);   <- NULL birth: lower unjudgeable
    events: (1, 1, '2000-06-01'),   <- inside           -> ok
            (2, 1, '2030-01-01'),   <- after death      -> violation (upper)
            (3, 2, '1995-01-01'),   <- inside           -> ok
            (4, 2, '2050-01-01'),   <- living, no upper -> ok (the open interval)
            (5, 3, '1999-01-01'),   <- before birth     -> violation (lower)
            (6, 99, '2000-01-01'),  <- orphan           -> excluded (inner join)
            (7, 4, '2005-01-01');   <- NULL birth       -> skipped cleanly

  Joined rows: 6 (the orphan excluded). Violations of birth <= event
  <= death: {2, 5} = 2. Start-only (no end): {5} = 1. End-only (no
  start): {2} = 1.

``lives`` / ``visits`` (PARENT_COVERAGE, target = lives)::

    visits: (1, '2020-01-01'), (1, '2021-01-01'), (2, '2022-01-01')

  Person 1 has 2 visits, person 2 has 1, persons 3 and 4 have none.
  min_children default 1: violations {3, 4} = 2 of 4 rows.
  min_children 2: violations {2, 3, 4} = 3. min_children 0: none.

``policies`` / ``claims`` (composite keys, PARENT_COVERAGE)::

    policies: (1, 10, 100.0), (2, 20, 200.0)
    claims:   (1, 10, 50.0),  <- matches policy 1 whole
              (1, 20, 60.0),  <- partial: policy_no matches, region does not
              (3, 10, 70.0);  <- orphan

  min_children 1: policy 2 has no claim -> 1 violation. The partial
  match does not cover policy 1 (already covered whole by (1, 10)), and
  a per-column comparison would call claim (1, 20) a match for policy 2
  -- the false clean bill of health the referential module documents.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SEED = """
    CREATE TABLE lives (
        person_id INTEGER PRIMARY KEY,
        birth_date TEXT,
        death_date TEXT,
        city_id INTEGER
    );
    INSERT INTO lives (person_id, birth_date, death_date, city_id) VALUES
        (1, '1990-01-01', '2020-06-15', 10),
        (2, '1985-05-20', NULL,         10),
        (3, '2000-11-30', '2001-01-01', 20),
        (4, NULL,         '2010-01-01', 30);

    CREATE TABLE events (
        event_id INTEGER PRIMARY KEY,
        person_id INTEGER,
        event_date TEXT
    );
    INSERT INTO events (event_id, person_id, event_date) VALUES
        (1, 1, '2000-06-01'),
        (2, 1, '2030-01-01'),
        (3, 2, '1995-01-01'),
        (4, 2, '2050-01-01'),
        (5, 3, '1999-01-01'),
        (6, 99, '2000-01-01'),
        (7, 4, '2005-01-01');

    CREATE TABLE visits (
        person_id INTEGER,
        visit_date TEXT
    );
    INSERT INTO visits (person_id, visit_date) VALUES
        (1, '2020-01-01'),
        (1, '2021-01-01'),
        (2, '2022-01-01');

    CREATE TABLE policies (
        policy_no INTEGER,
        region_id INTEGER,
        premium REAL
    );
    INSERT INTO policies (policy_no, region_id, premium) VALUES
        (1, 10, 100.0),
        (2, 20, 200.0);

    CREATE TABLE claims (
        policy_no INTEGER,
        region_id INTEGER,
        amount REAL
    );
    INSERT INTO claims (policy_no, region_id, amount) VALUES
        (1, 10, 50.0),
        (1, 20, 60.0),
        (3, 10, 70.0);

    CREATE TABLE empty_lives (person_id INTEGER PRIMARY KEY, birth_date TEXT);
"""

#: The hand-counted TEMPORAL_WINDOW params (target = events).
WINDOW = {
    "parent_table": "lives",
    "event_column": "event_date",
    "start_column": "birth_date",
    "end_column": "death_date",
    "join_keys": [["person_id", "person_id"]],
}

#: The hand-counted PARENT_COVERAGE params (target = lives).
COVERAGE = {"child_table": "visits", "join_keys": [["person_id", "person_id"]]}


def _cov(child: Any, **extra: Any) -> dict[str, Any]:
    """Build PARENT_COVERAGE params around the seed's single join key.

    Args:
        child: The ``child_table`` value — valid or deliberately invalid.
        **extra: Overrides for ``join_keys`` / ``min_children``.

    Returns:
        The params dict with the hand-counted join key.

    Example:
        params = _cov("visits", min_children=2)
    """
    return {"child_table": child, "join_keys": [["person_id", "person_id"]], **extra}


@pytest.fixture
def cross_db(make_sqlite_db) -> Path:
    """The hand-counted cross-table seed, as a SQLite file."""
    return make_sqlite_db("cross.db", SEED)


@pytest.fixture
def sqlite_dsn(cross_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{cross_db}"


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A writable connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///cross.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str,
    thresholds: dict[str, Any] | None = None,
) -> RuleConfig:
    """Build one cross-table rule.

    Args:
        expression: ``TEMPORAL_WINDOW`` or ``PARENT_COVERAGE``.
        params: The rule's params dict.
        table: The target table pattern.
        thresholds: Optional ladder, as a dict.

    Returns:
        The rule config.

    Example:
        rule = _rule("PARENT_COVERAGE", COVERAGE, table="lives")
    """
    return RuleConfig(
        name=f"{expression.lower()}_{table}",
        dimension="consistency",
        severity="error",
        scope=RuleScope(table_pattern=table),
        expression=expression,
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
        issues = _apply(dsn, _rule("PARENT_COVERAGE", COVERAGE, table="lives"))
    """
    issues, _ = apply_rules(
        run_id="run-dqt06",
        connection_config=_conn_cfg(sqlite_dsn),
        rules=[rule],
        discovered_tables=discover_schema(_conn_cfg(sqlite_dsn)),
    )
    return issues


class TestTemporalWindowVerdicts:
    """The window verdicts, hand-counted from the seed."""

    def test_events_outside_the_window_are_counted(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", dict(WINDOW), table="events"))

        assert len(issues) == 1
        assert "outside the window" in issues[0].message
        assert issues[0].evidence["out_of_window_count"] == 2
        assert issues[0].evidence["total_rows"] == 6

    def test_a_living_person_is_an_open_interval(self, sqlite_dsn: str) -> None:
        """Event 4 (year 2050) belongs to person 2, whose death_date is
        NULL: with no upper bound, no event can violate it."""
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", dict(WINDOW), table="events"))

        assert len(issues) == 1
        # The two violations are events 2 and 5; event 4 is not among them.
        assert issues[0].evidence["out_of_window_count"] == 2

    def test_start_only_judges_the_lower_bound(self, sqlite_dsn: str) -> None:
        params = {key: value for key, value in WINDOW.items() if key != "end_column"}
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", params, table="events"))

        assert len(issues) == 1
        assert issues[0].evidence["out_of_window_count"] == 1

    def test_end_only_judges_the_upper_bound(self, sqlite_dsn: str) -> None:
        params = {key: value for key, value in WINDOW.items() if key != "start_column"}
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", params, table="events"))

        assert len(issues) == 1
        assert issues[0].evidence["out_of_window_count"] == 1

    def test_orphans_are_excluded_from_the_join(self, sqlite_dsn: str) -> None:
        """Event 6 names person 99, who does not exist: the inner join
        excludes it, and FOREIGN_KEY owns orphans."""
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", dict(WINDOW), table="events"))

        assert issues[0].evidence["total_rows"] == 6  # seven events, one orphan

    def test_a_null_birth_skips_the_lower_bound_cleanly(self, sqlite_dsn: str) -> None:
        """Person 4's birth_date is NULL: event 7 is unjudgeable against
        the lower bound and is not a violation."""
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", dict(WINDOW), table="events"))

        assert issues[0].evidence["out_of_window_count"] == 2  # events 2 and 5 only

    def test_count_and_percent_thresholds_have_a_denominator(self, sqlite_dsn: str) -> None:
        warned = _apply(
            sqlite_dsn,
            _rule(
                "TEMPORAL_WINDOW",
                dict(WINDOW),
                table="events",
                thresholds={"warn_at": 1, "fail_at": 5},
            ),
        )
        percent = _apply(
            sqlite_dsn,
            _rule(
                "TEMPORAL_WINDOW",
                dict(WINDOW),
                table="events",
                thresholds={"fail_percent_at": 30},
            ),
        )

        assert len(warned) == 1
        assert warned[0].severity == "warning"
        assert warned[0].evidence["threshold_tier"] == "warn"
        # 2 of 6 joined rows is ~33% >= 30.
        assert len(percent) == 1
        assert percent[0].evidence["threshold_tier"] == "fail"

    def test_an_empty_child_table_is_a_clean_verdict(self, sqlite_dsn: str) -> None:
        """No events at all: the aggregate answers 0/0, and zero
        violations pass."""
        conn = sqlite3.connect(sqlite_dsn.replace("sqlite:///", ""))
        try:
            conn.executescript("DELETE FROM events;")
            conn.commit()
        finally:
            conn.close()
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", dict(WINDOW), table="events"))

        assert issues == []

    def test_an_empty_parent_table_is_a_clean_verdict(self, sqlite_dsn: str) -> None:
        """The join has no rows to judge: a clean verdict, not a crash."""
        conn = sqlite3.connect(sqlite_dsn.replace("sqlite:///", ""))
        try:
            conn.executescript("DELETE FROM lives;")
            conn.commit()
        finally:
            conn.close()
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", dict(WINDOW), table="events"))

        assert issues == []


class TestParentCoverageVerdicts:
    """The coverage verdicts, hand-counted from the seed."""

    def test_uncovered_parents_are_counted(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("PARENT_COVERAGE", dict(COVERAGE), table="lives"))

        assert len(issues) == 1
        assert "fewer than" in issues[0].message
        assert issues[0].evidence["undercovered_count"] == 2
        assert issues[0].evidence["total_rows"] == 4

    def test_min_children_raises_the_bar(self, sqlite_dsn: str) -> None:
        params = {**COVERAGE, "min_children": 2}
        issues = _apply(sqlite_dsn, _rule("PARENT_COVERAGE", params, table="lives"))

        assert len(issues) == 1
        assert issues[0].evidence["undercovered_count"] == 3
        assert issues[0].evidence["min_children"] == 2

    def test_min_children_zero_violates_nothing(self, sqlite_dsn: str) -> None:
        params = {**COVERAGE, "min_children": 0}
        issues = _apply(sqlite_dsn, _rule("PARENT_COVERAGE", params, table="lives"))

        assert issues == []

    def test_composite_keys_are_matched_whole(self, sqlite_dsn: str) -> None:
        """Claim (1, 20) shares policy_no with policy 1 but not its
        region: a per-column comparison would call it a match for policy
        2. Policy 2 has no claim at all -> 1 violation."""
        params = {
            "child_table": "claims",
            "join_keys": [["policy_no", "policy_no"], ["region_id", "region_id"]],
        }
        issues = _apply(sqlite_dsn, _rule("PARENT_COVERAGE", params, table="policies"))

        assert len(issues) == 1
        assert issues[0].evidence["undercovered_count"] == 1

    def test_an_empty_parent_table_is_a_clean_verdict(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule(
                "PARENT_COVERAGE",
                {**COVERAGE, "child_table": "empty_lives"},
                table="empty_lives",
            ),
        )

        assert issues == []

    def test_an_empty_child_table_covers_nothing(self, sqlite_dsn: str) -> None:
        """Every parent row is uncovered when the child is empty."""
        params = {
            "child_table": "empty_lives",
            "join_keys": [["person_id", "person_id"]],
        }
        issues = _apply(sqlite_dsn, _rule("PARENT_COVERAGE", params, table="lives"))

        assert len(issues) == 1
        assert issues[0].evidence["undercovered_count"] == 4

    def test_count_thresholds_tier_the_count(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule(
                "PARENT_COVERAGE",
                dict(COVERAGE),
                table="lives",
                thresholds={"warn_at": 1, "fail_at": 5},
            ),
        )

        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_percent_thresholds_have_a_denominator(self, sqlite_dsn: str) -> None:
        """2 of 4 parent rows is exactly 50%."""
        issues = _apply(
            sqlite_dsn,
            _rule(
                "PARENT_COVERAGE",
                dict(COVERAGE),
                table="lives",
                thresholds={"fail_percent_at": 50},
            ),
        )

        assert len(issues) == 1
        assert issues[0].evidence["threshold_tier"] == "fail"


class TestCrossTableValidationRefusesLoudly:
    """Every name is checked against the discovered schema; the raw text
    never reaches SQL."""

    @pytest.mark.parametrize(
        ("expression", "params", "table"),
        [
            ("PARENT_COVERAGE", {"join_keys": [["person_id", "person_id"]]}, "lives"),
            ("PARENT_COVERAGE", _cov("nope"), "lives"),
            ("PARENT_COVERAGE", _cov("x; DROP TABLE lives; --"), "lives"),
            ("PARENT_COVERAGE", {"child_table": "visits"}, "lives"),
            ("PARENT_COVERAGE", _cov("visits", join_keys=[]), "lives"),
            ("PARENT_COVERAGE", _cov("visits", join_keys=[["person_id"]]), "lives"),
            ("PARENT_COVERAGE", _cov("visits", join_keys=[["nope", "person_id"]]), "lives"),
            ("PARENT_COVERAGE", _cov("visits", join_keys=[["person_id", "nope"]]), "lives"),
            ("PARENT_COVERAGE", _cov("visits", min_children=True), "lives"),
            ("PARENT_COVERAGE", _cov("visits", min_children=-1), "lives"),
            ("PARENT_COVERAGE", _cov("visits", min_children="1"), "lives"),
            (
                "TEMPORAL_WINDOW",
                {
                    "event_column": "event_date",
                    "start_column": "birth_date",
                    "join_keys": [["person_id", "person_id"]],
                },
                "events",
            ),
            ("TEMPORAL_WINDOW", {**WINDOW, "parent_table": "nope"}, "events"),
            ("TEMPORAL_WINDOW", {**WINDOW, "event_column": "nope"}, "events"),
            ("TEMPORAL_WINDOW", {**WINDOW, "start_column": "event_id"}, "events"),
            ("TEMPORAL_WINDOW", {**WINDOW, "end_column": "nope"}, "events"),
            ("TEMPORAL_WINDOW", {**WINDOW, "join_keys": [["nope", "person_id"]]}, "events"),
            ("TEMPORAL_WINDOW", {**WINDOW, "join_keys": [["person_id", "nope"]]}, "events"),
        ],
    )
    def test_invalid_params_produce_an_error_issue(
        self, sqlite_dsn: str, expression: str, params: dict, table: str
    ) -> None:
        issues = _apply(sqlite_dsn, _rule(expression, params, table=table))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert expression in issues[0].message

    def test_temporal_window_needs_at_least_one_bound(self, sqlite_dsn: str) -> None:
        params = {
            key: value for key, value in WINDOW.items() if key not in ("start_column", "end_column")
        }
        issues = _apply(sqlite_dsn, _rule("TEMPORAL_WINDOW", params, table="events"))

        assert len(issues) == 1
        assert issues[0].severity == "error"

    def test_the_tables_survive_the_injection_attempt(self, sqlite_dsn: str) -> None:
        _apply(
            sqlite_dsn,
            _rule("PARENT_COVERAGE", _cov("x; DROP TABLE lives; --"), table="lives"),
        )
        connection = sqlite3.connect(sqlite_dsn.replace("sqlite:///", ""))
        try:
            rows = connection.execute("SELECT COUNT(*) FROM lives").fetchone()[0]
        finally:
            connection.close()

        assert rows == 4

    def test_sentinels_on_cross_table_rules_are_refused(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule("PARENT_COVERAGE", {**COVERAGE, "sentinels": ["N/A"]}, table="lives"),
        )

        assert len(issues) == 1
        assert "only on not null" in issues[0].message.lower()

    def test_quarantine_refuses_cross_table_rules(self, cross_db: Path) -> None:
        from dqt.common.storage import RunStore  # noqa: PLC0415
        from dqt.sql.cleansing import CleansingConfig, cleanse_plan  # noqa: PLC0415

        config = ConnectionConfig(id="q", dsn=f"sqlite:///{cross_db}", read_only=False)
        store = RunStore(db_path=cross_db.parent / "runs_q6.db")
        store.init_schema()

        with pytest.raises(ValueError, match="PARENT_COVERAGE"):
            cleanse_plan(
                config,
                [
                    CleansingConfig(
                        table_name="lives",
                        column_name=None,
                        operation="quarantine",
                        params={
                            "rule": {"expression": "PARENT_COVERAGE", **COVERAGE},
                            "reason": "r",
                        },
                    )
                ],
                store=store,
            )
