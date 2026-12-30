"""Rich profiling: type-gated counters in the single pass (parity DQT-11).

``SqlProfiler`` upgrades from the basic five statistics toward
fg-data-profiling / DataCleaner depth **without breaking the single-pass-per-
table invariant** (``test_profiling_cost.py`` counts statements): the new
counters are type-gated aggregates that ride the *same* one ``SELECT`` per
table, never a query of their own.

* Numeric columns (``supports_mean``): ``zero_count``, ``negative_count``,
  and the dialect's ``stddev`` — PostgreSQL ``STDDEV_SAMP`` and SQL Server
  ``STDEV`` (sample), SQLite ``None`` (no genuine one, reported honestly).
* Text columns (``is_text_type``): ``empty_string_count``, ``min_length``,
  ``max_length`` (via ``char_length_sql``, the DQT-03 honest character count).

The seed below is hand-counted. ``metrics`` has five rows::

    id  amount  code
    1   0       'abc'   (length 3)
    2   -5      ''      (length 0, empty string)
    3   10      'de'    (length 2)
    4   0       NULL
    5   -1      'f'     (length 1)

* ``amount`` (numeric): zero_count 2 (ids 1, 4), negative_count 2 (-5, -1),
  stddev None on SQLite.
* ``code`` (text): empty_string_count 1 (id 2), min_length 0 (''),
  max_length 3 ('abc'); the NULL (id 4) is excluded from MIN/MAX.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, ProfilingConfig
from dqt.sql.dialects.postgresql import PostgresqlDialect
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.dialects.sqlserver import SqlServerDialect
from dqt.sql.profiling import SqlProfiler, _format_mask
from dqt.sql.schema_discovery import discover_schema
from tests.counting import CountingConnection

#: A text column whose values make the masks unambiguous: ASCII-letter/code
#: format, Persian digits, ASCII digits, and a bare word — plus an INTEGER
#: column, so mining skips a non-text column too.
PATTERN_SEED = """
    CREATE TABLE codes (id INTEGER, code TEXT);
    INSERT INTO codes (id, code) VALUES
        (1, 'abc-1234'), (2, 'abc-5678'),
        (3, '۱۲۳۴'), (4, '۵۶۷۸'),
        (5, '1234'),
        (6, 'xyz');
"""

SEED = """
    CREATE TABLE metrics (
        id INTEGER PRIMARY KEY,
        amount INTEGER,
        code TEXT
    );
    INSERT INTO metrics (id, amount, code) VALUES
        (1, 0, 'abc'),
        (2, -5, ''),
        (3, 10, 'de'),
        (4, 0, NULL),
        (5, -1, 'f');
"""


def _profile(
    make_sqlite_db: Callable[[str, str], Path],
    script: str = SEED,
    name: str = "prof.db",
) -> Any:
    """Profile a seeded database and return its table profiles.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        script: The seed script.
        name: Distinct database filename.

    Returns:
        The list of table profiles.

    Example:
        profiles = _profile(make_sqlite_db)
    """
    db = make_sqlite_db(name, script)
    config = ConnectionConfig(id="p", dsn=f"sqlite:///{db}")
    return SqlProfiler(config).profile_tables(discover_schema(config))


def _column(profiles: Any, column_name: str) -> Any:
    """Return one column's profile by name.

    Args:
        profiles: The table profiles from :func:`_profile`.
        column_name: The column to find.

    Returns:
        The column's profile.

    Example:
        amount = _column(profiles, "amount")
    """
    return {c.column_name: c for c in profiles[0].columns}[column_name]


class TestTypeGatedCounters:
    """The numeric and text counters, hand-counted from the seed."""

    def test_numeric_counters(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        amount = _column(_profile(make_sqlite_db), "amount")

        assert amount.zero_count == 2  # ids 1, 4
        assert amount.negative_count == 2  # -5, -1
        # SQLite has no genuine stddev; it reports None, not a population
        # figure passed off as the sample the other engines give.
        assert amount.stddev_value is None

    def test_text_counters(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        code = _column(_profile(make_sqlite_db), "code")

        assert code.empty_string_count == 1  # id 2
        assert code.min_length == 0  # '' — LENGTH('') is 0
        assert code.max_length == 3  # 'abc'; the NULL is excluded

    def test_a_numeric_column_has_no_text_counters(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        amount = _column(_profile(make_sqlite_db), "amount")

        assert amount.empty_string_count is None
        assert amount.min_length is None
        assert amount.max_length is None

    def test_a_text_column_has_no_numeric_counters(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        code = _column(_profile(make_sqlite_db), "code")

        assert code.zero_count is None
        assert code.negative_count is None
        assert code.stddev_value is None

    def test_an_empty_table_reports_none_not_a_crash(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """SUM/MIN/MAX over no rows are NULL — read as None, not zero."""
        profiles = _profile(
            make_sqlite_db,
            "CREATE TABLE metrics (id INTEGER, amount INTEGER, code TEXT);",
            "empty.db",
        )

        assert _column(profiles, "amount").zero_count is None
        assert _column(profiles, "code").empty_string_count is None
        assert _column(profiles, "code").min_length is None


class TestSinglePassIsPreserved:
    """The counters add expressions to the one SELECT, not queries."""

    def test_a_mixed_table_still_costs_one_query(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import dqt.sql.profiling as profiling_module  # noqa: PLC0415

        db = make_sqlite_db("cost.db", SEED)
        config = ConnectionConfig(id="p", dsn=f"sqlite:///{db}")
        tables = discover_schema(config)
        seen: list[str] = []
        real_connect = profiling_module.get_connection

        def counting_connect(connection_config: ConnectionConfig) -> Any:
            wrapper = CountingConnection(real_connect(connection_config))
            wrapper.statements = seen
            return wrapper

        monkeypatch.setattr(profiling_module, "get_connection", counting_connect)
        SqlProfiler(config).profile_tables(tables)

        assert len(seen) == 1, f"expected one aggregate query, ran {len(seen)}: {seen}"


class TestStddevSql:
    """Each dialect's stddev expression, asked directly (no server needed)."""

    def test_postgresql_gives_a_sample_deviation(self) -> None:
        assert PostgresqlDialect().stddev_sql('"x"') == 'STDDEV_SAMP("x")'

    def test_sql_server_gives_a_sample_deviation(self) -> None:
        assert SqlServerDialect().stddev_sql('"x"') == 'STDEV("x")'

    def test_sqlite_has_no_genuine_deviation(self) -> None:
        assert SqliteDialect().stddev_sql('"x"') is None


class TestNumericValueSql:
    """A dialect whose numeric type needs a cast says so; the rest pass through."""

    def test_postgresql_casts_money(self) -> None:
        assert (
            PostgresqlDialect().numeric_value_sql('"price"', "money") == 'CAST("price" AS NUMERIC)'
        )

    def test_postgresql_leaves_other_numeric_types_alone(self) -> None:
        assert PostgresqlDialect().numeric_value_sql('"amount"', "numeric") == '"amount"'

    def test_sqlite_passes_through(self) -> None:
        assert SqliteDialect().numeric_value_sql('"x"', "integer") == '"x"'

    def test_sql_server_passes_through(self) -> None:
        assert SqlServerDialect().numeric_value_sql('"x"', "int") == '"x"'


class TestFormatMask:
    """The character-class mask, unit-tested (parity DQT-11, contract item 2)."""

    def test_persian_digits_mask_to_persian_nines(self) -> None:
        assert _format_mask("۱۲۳۴") == "۹۹۹۹"

    def test_ascii_digits_mask_to_ascii_nines(self) -> None:
        assert _format_mask("1234") == "9999"

    def test_persian_and_ascii_digits_are_different_masks(self) -> None:
        # The whole point: a mixed-encoding column shows two masks, so the
        # bug that mixing ۹ and 9 in one column is a visual finding.
        assert _format_mask("۱۲") == "۹۹"
        assert _format_mask("12") == "99"
        assert _format_mask("۱۲") != _format_mask("12")

    def test_letters_and_punctuation_are_kept(self) -> None:
        assert _format_mask("abc-1234") == "AAA-9999"

    def test_persian_letters_mask_to_feh(self) -> None:
        assert _format_mask("سلام123") == "فففف999"

    def test_persian_date_mask(self) -> None:
        # The contract's example shape.
        assert _format_mask("۱۳۹۹/۰۱/۰۱") == "۹۹۹۹/۹۹/۹۹"

    def test_whitespace_is_literal(self) -> None:
        # Every ASCII letter masks to the one canonical ``A``; the space
        # between them is kept literally.
        assert _format_mask("a b") == "A A"


class TestPatternMining:
    """extract_patterns mines masks; off by default, costing no query."""

    def test_mining_is_off_by_default(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        db = make_sqlite_db("pat_off.db", PATTERN_SEED)
        config = ConnectionConfig(id="p", dsn=f"sqlite:///{db}")
        profiles = SqlProfiler(config).profile_tables(discover_schema(config))
        code = {c.column_name: c for c in profiles[0].columns}["code"]

        assert code.format_patterns is None

    def test_mining_attaches_top_masks_by_frequency(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        db = make_sqlite_db("pat.db", PATTERN_SEED)
        config = ConnectionConfig(id="p", dsn=f"sqlite:///{db}")
        profiler = SqlProfiler(config, profiling=ProfilingConfig(extract_patterns=True))
        profiles = profiler.profile_tables(discover_schema(config))
        code = {c.column_name: c for c in profiles[0].columns}["code"]

        assert code.format_patterns is not None
        patterns = {p["pattern"]: p["count"] for p in code.format_patterns}
        assert patterns["AAA-9999"] == 2
        assert patterns["۹۹۹۹"] == 2  # Persian digits — its own mask
        assert patterns["9999"] == 1  # ASCII digits — a different mask
        assert patterns["AAA"] == 1
        # Ordered by frequency, most common first.
        assert code.format_patterns[0] == {"pattern": "AAA-9999", "count": 2}
