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

from dqt.common.models import ConnectionConfig
from dqt.sql.dialects.postgresql import PostgresqlDialect
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.dialects.sqlserver import SqlServerDialect
from dqt.sql.profiling import SqlProfiler
from dqt.sql.schema_discovery import discover_schema
from tests.counting import CountingConnection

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
