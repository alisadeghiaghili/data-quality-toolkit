"""String-hygiene rules and their knobs (parity task DQT-03).

``STRING_LENGTH`` counts non-NULL values whose character length falls
outside ``[min, max]``; ``WHITESPACE`` counts non-NULL values failing one
of three closed modes. Both are column-level count-based rules: grouped
single-pass aggregates, row filters, threshold ladders, bounded samples and
quarantine moves, like every other count-based column expression.

Hand-counted seed (``articles``, 9 rows)::

    id  title       code
    1   'abcde'     'xy'
    2   NULL        'abc'      <- NULL: never a violation of either rule
    3   'ab'        'abcdef'
    4   '     '     'z'        <- five spaces: length 5, blank-only, has '  '
    5   'abcd'      'abcde'
    6   'abc def'   'a  b'     <- code has an internal double space
    7   ''          'ab'       <- empty string: length 0, blank-only
    8   'تهران '    'abc'      <- Persian, trailing space: 6 characters
    9   'دو'        'abc'      <- Persian: 2 characters, 4 UTF-8 bytes

Facts the tests lean on (character counts, not bytes):

- ``STRING_LENGTH`` title ``min=5``: {3, 5, 7, 9} = 4 violations.
- ``STRING_LENGTH`` title ``min=3, max=5``: {3, 6, 7, 8, 9} = 5.
- ``STRING_LENGTH`` title ``min=6``: {1, 3, 4, 5, 7, 9} = 6 -- id 8
  ('تهران ', 6 characters) passes; a trim-based length would call it 5
  and fail it.
- ``STRING_LENGTH`` title ``max=5``: {6, 8} = 2.
- ``STRING_LENGTH`` title ``min=3``: {3, 7, 9} = 3 -- the Persian row id 9
  ('دو', 2 characters / 4 bytes) violates; a byte count would pass it.
- ``STRING_LENGTH`` code ``min=2``: {4} = 1.
- ``WHITESPACE`` title ``leading_or_trailing``: {4, 8} = 2.
- ``WHITESPACE`` title ``blank_only``: {4, 7} = 2.
- ``WHITESPACE`` title ``internal_double``: {4} = 1 (five spaces contain
  two consecutive spaces).
- ``WHITESPACE`` code ``internal_double``: {6} = 1.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dqt.common.models import (
    ConnectionConfig,
    RuleConfig,
    RuleFilter,
    RuleScope,
)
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

SEED = """
    CREATE TABLE articles (
        id INTEGER PRIMARY KEY,
        title TEXT,
        code TEXT
    );
    INSERT INTO articles (id, title, code) VALUES
        (1, 'abcde',   'xy'),
        (2, NULL,      'abc'),
        (3, 'ab',      'abcdef'),
        (4, '     ',   'z'),
        (5, 'abcd',    'abcde'),
        (6, 'abc def', 'a  b'),
        (7, '',        'ab'),
        (8, 'تهران ',  'abc'),
        (9, 'دو',      'abc');
"""

PERSIAN_SHORT = "دو"
PERSIAN_TRAILING = "تهران "


@pytest.fixture
def articles_db(make_sqlite_db) -> Path:
    """The hand-counted articles seed, as a SQLite file."""
    return make_sqlite_db("articles.db", SEED)


@pytest.fixture
def sqlite_dsn(articles_db: Path) -> str:
    """The seed database as a DSN."""
    return f"sqlite:///{articles_db}"


def _conn_cfg(dsn: str) -> ConnectionConfig:
    """A writable connection config for *dsn*.

    Args:
        dsn: The database DSN.

    Returns:
        The connection config.

    Example:
        cfg = _conn_cfg("sqlite:///articles.db")
    """
    return ConnectionConfig(id="t", dsn=dsn)


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    column: str = "title",
    thresholds: dict[str, Any] | None = None,
    row_filter: RuleFilter | None = None,
) -> RuleConfig:
    """Build one hygiene rule over the seed table.

    Args:
        expression: ``STRING_LENGTH`` or ``WHITESPACE``.
        params: The rule's params dict.
        column: The checked column.
        thresholds: Optional ladder, as a dict.
        row_filter: Optional row-subset filter.

    Returns:
        The rule config.

    Example:
        rule = _rule("STRING_LENGTH", {"min": 5})
    """
    return RuleConfig(
        name=f"{expression.lower()}_{column}",
        dimension="validity",
        severity="error",
        scope=RuleScope(table_pattern="articles", column_pattern=column),
        expression=expression,
        params=params,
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
        issues = _apply(dsn, _rule("STRING_LENGTH", {"min": 5}))
    """
    issues, _ = apply_rules(
        run_id="run-hygiene",
        connection_config=_conn_cfg(sqlite_dsn),
        rules=[rule],
        discovered_tables=discover_schema(_conn_cfg(sqlite_dsn)),
    )
    return issues


class TestStringLengthCountsByHand:
    """The count arithmetic, hand-counted from the seed table."""

    def test_min_bound_counts_values_shorter_than_the_bound(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 5}))

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 4
        assert issues[0].evidence["total_rows"] == 9
        assert "outside length bounds" in issues[0].message

    def test_max_bound_counts_values_longer_than_the_bound(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"max": 5}))

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 2

    def test_both_bounds_count_either_side(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 3, "max": 5}))

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 5

    def test_nulls_are_never_violations(self, sqlite_dsn: str) -> None:
        # min=99 flags every non-NULL title: 8 of 9 rows -- the NULL row 2
        # is "not applicable", not "too short".
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 99}))

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 8

    def test_persian_values_count_characters_not_bytes(self, sqlite_dsn: str) -> None:
        # min=3: 'دو' is 2 characters (4 UTF-8 bytes) -- a character count
        # fails it, a byte count would pass it.
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 3}))

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 3

    def test_trailing_spaces_count_toward_the_length(self, sqlite_dsn: str) -> None:
        # min=6: 'تهران ' is 6 characters, so it passes; a trim-based length
        # would call it 5 and fail it. The five-space row (5 characters)
        # fails on its true length.
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 6}))

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 6

    def test_the_clean_column_produces_nothing(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 0}))

        assert issues == []


class TestStringLengthValidationRefusesLoudly:
    """Bad bounds are error issues naming the refusal, before any query."""

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"min": -1},
            {"max": -1},
            {"min": 2.5},
            {"max": 5.5},
            {"min": 5, "max": 3},
        ],
    )
    def test_invalid_bounds_produce_an_error_issue(self, sqlite_dsn: str, params: dict) -> None:
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", params))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "params.min" in issues[0].message or "params.max" in issues[0].message

    @pytest.mark.parametrize("bad", [True, "5"])
    def test_the_config_layer_refuses_non_numeric_bounds_before_anything_else(
        self, bad: Any
    ) -> None:
        """RuleConfig's params validator is the first line: a bool or a
        string bound never reaches the engine, where checked_length_bound
        would refuse it the same way (the quarantine path, which bypasses
        RuleConfig, still meets the validator there)."""
        with pytest.raises(ValidationError):
            RuleConfig(
                name="sl_bool",
                dimension="validity",
                severity="error",
                scope=RuleScope(table_pattern="articles", column_pattern="title"),
                expression="STRING_LENGTH",
                params={"min": bad},
            )

    def test_sentinels_on_string_length_are_refused(self, sqlite_dsn: str) -> None:
        # The DQT-02 guard: sentinels belong to NOT NULL only.
        issues = _apply(sqlite_dsn, _rule("STRING_LENGTH", {"min": 5, "sentinels": ["N/A"]}))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "only on not null" in issues[0].message.lower()


class TestWhitespaceModesAreHandCounted:
    """The three closed modes, hand-counted from the seed table."""

    def test_leading_or_trailing_finds_trimmed_away_edges(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("WHITESPACE", {"mode": "leading_or_trailing"}))

        assert len(issues) == 1
        assert issues[0].evidence["whitespace_violation_count"] == 2

    def test_blank_only_finds_empty_and_whitespace_values(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("WHITESPACE", {"mode": "blank_only"}))

        assert len(issues) == 1
        assert issues[0].evidence["whitespace_violation_count"] == 2

    def test_internal_double_finds_consecutive_spaces(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("WHITESPACE", {"mode": "internal_double"}))

        assert len(issues) == 1
        assert issues[0].evidence["whitespace_violation_count"] == 1

    def test_internal_double_on_the_code_column(self, sqlite_dsn: str) -> None:
        issues = _apply(
            sqlite_dsn,
            _rule("WHITESPACE", {"mode": "internal_double"}, column="code"),
        )

        assert len(issues) == 1
        assert issues[0].evidence["whitespace_violation_count"] == 1

    def test_the_clean_column_produces_nothing(self, sqlite_dsn: str) -> None:
        issues = _apply(sqlite_dsn, _rule("WHITESPACE", {"mode": "blank_only"}, column="code"))

        assert issues == []

    @pytest.mark.parametrize("params", [{}, {"mode": "trailing"}, {"mode": True}, {"mode": 5}])
    def test_invalid_modes_produce_an_error_issue(self, sqlite_dsn: str, params: dict) -> None:
        issues = _apply(sqlite_dsn, _rule("WHITESPACE", params))

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "mode" in issues[0].message


class TestTheKnobsWireIn:
    """Filters, thresholds and samples behave as they do for every
    count-based column rule -- the shared machinery, not a new one."""

    def test_filter_narrows_the_population_first(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "STRING_LENGTH",
            {"min": 5},
            row_filter=RuleFilter(column="id", op="greater_than", value=4),
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].evidence["length_violation_count"] == 3
        assert issues[0].evidence["total_rows"] == 5

    def test_thresholds_tier_the_violation_count(self, sqlite_dsn: str) -> None:
        rule = _rule(
            "STRING_LENGTH",
            {"min": 5},
            thresholds={"warn_at": 2, "fail_at": 10},
        )
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_sample_rows_carry_the_violating_rows(self, sqlite_dsn: str) -> None:
        rule = _rule("STRING_LENGTH", {"min": 5, "sample_rows": True})
        issues = _apply(sqlite_dsn, rule)

        assert len(issues) == 1
        rows = issues[0].evidence["sample_rows"]
        assert sorted(row["id"] for row in rows) == [3, 5, 7, 9]
        assert any(row["title"] == PERSIAN_SHORT for row in rows)


class TestQuarantineMovesTheCountedSet:
    """The plan/apply/revert triple for both new expressions."""

    @pytest.fixture
    def quarantine_env(
        self, make_sqlite_db, tmp_path: Path
    ) -> tuple[ConnectionConfig, RunStore, Path]:
        """Seed, destination and store -- built the way the DBA builds them."""
        database = make_sqlite_db("articles_q.db", SEED)
        config = ConnectionConfig(id="q", dsn=f"sqlite:///{database}", read_only=False)
        source = next(t for t in discover_schema(config) if t.table_name == "articles")
        ddl = quarantine_ddl(SqliteDialect(), source, "articles_quarantined")
        with sqlite3.connect(database) as connection:
            connection.executescript(ddl)
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()
        return config, store, database

    @staticmethod
    def _config(rule: dict[str, Any]) -> CleansingConfig:
        return CleansingConfig(
            table_name="articles",
            column_name=None,
            operation="quarantine",
            params={"rule": rule, "reason": "title must be clean"},
        )

    @staticmethod
    def _rows(database: Path, table: str) -> list[tuple[Any, ...]]:
        with sqlite3.connect(database) as connection:
            return [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")]

    def test_string_length_plan_moves_the_counted_set(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(
            config,
            [self._config({"expression": "STRING_LENGTH", "column": "title", "min": 5})],
            store=store,
        )

        assert [entry.row_key["id"] for entry in plan.changes] == [3, 5, 7, 9]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in self._rows(database, "articles")] == [1, 2, 4, 6, 8]
        assert [row[0] for row in self._rows(database, "articles_quarantined")] == [3, 5, 7, 9]

        revert(plan.plan_id, config, store=store)

        assert [row[0] for row in self._rows(database, "articles")] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
        assert any(row[1] == PERSIAN_TRAILING for row in self._rows(database, "articles"))

    def test_whitespace_plan_moves_the_counted_set(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(
            config,
            [self._config({"expression": "WHITESPACE", "column": "title", "mode": "blank_only"})],
            store=store,
        )

        assert [entry.row_key["id"] for entry in plan.changes] == [4, 7]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in self._rows(database, "articles")] == [1, 2, 3, 5, 6, 8, 9]

    def test_invalid_parameters_refuse_at_plan_time(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, _ = quarantine_env

        with pytest.raises(ValueError):
            cleanse_plan(
                config,
                [self._config({"expression": "STRING_LENGTH", "column": "title"})],
                store=store,
            )
        with pytest.raises(ValueError):
            cleanse_plan(
                config,
                [self._config({"expression": "WHITESPACE", "column": "title", "mode": "trailing"})],
                store=store,
            )
