"""SQL UCC / functional-dependency discovery (parity DQT-12, part A).

``dqt.sql.dependencies`` discovers, in clean-room set-based SQL:

* **Unique Column Combinations** — single-column and two-column sets whose
  values are unique across the table (``COUNT(*)`` equals the count of
  distinct combinations);
* **Functional dependencies** ``X -> Y`` — the g1 violation ratio: the number
  of distinct ``(X, Y)`` pairs beyond the one per ``X``. Zero means the
  dependency holds; a positive number is the exact count of extra mappings.

Discovery is bounded: a table with more than ``max_columns`` columns is
refused by name (the pair scan is quadratic in the column count). NULLs are
not special-cased in v1 — a determinant or dependent riddled with NULLs needs
the caveat the module docstring states, and the seeds below carry none.

The seeds are hand-counted. ``addresses`` with a clean zip->city::

    ('12345', 'Tehran'), ('12345', 'Tehran'), ('54321', 'Shiraz')

gives zip_code -> city two distinct (zip, city) pairs and two distinct zips,
so zero violations. The violated seed::

    ('12345', 'Tehran'), ('12345', 'Shiraz'), ('54321', 'Shiraz')

gives three distinct pairs over two distinct zips: one violation.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.cli import _cmd_suggest_rules
from dqt.common.models import ConnectionConfig, ProfilingConfig
from dqt.exceptions import RuleEvaluationError
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql.dependencies import (
    discover_functional_dependencies,
    discover_unique_column_combinations,
)
from dqt.sql.profiling import SqlProfiler
from dqt.sql.schema_discovery import discover_schema
from dqt.suggest import suggest_rules

CLEAN_ZIP_CITY = """
    CREATE TABLE addresses (zip_code TEXT, city TEXT);
    INSERT INTO addresses (zip_code, city) VALUES
        ('12345', 'Tehran'), ('12345', 'Tehran'), ('54321', 'Shiraz');
"""

VIOLATED_ZIP_CITY = """
    CREATE TABLE addresses (zip_code TEXT, city TEXT);
    INSERT INTO addresses (zip_code, city) VALUES
        ('12345', 'Tehran'), ('12345', 'Shiraz'), ('54321', 'Shiraz');
"""

ORDER_LINES = """
    CREATE TABLE order_lines (order_id INTEGER, line_no INTEGER, qty INTEGER);
    INSERT INTO order_lines (order_id, line_no, qty) VALUES
        (1, 1, 5), (1, 2, 3), (2, 1, 7);
"""


def _setup(
    make_sqlite_db: Callable[[str, str], Path],
    script: str,
    name: str,
) -> tuple[Any, Any, Any]:
    """Build a connection, the single discovered table, and the dialect.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        script: The seed DDL/DML.
        name: Distinct database filename.

    Returns:
        ``(connection, table, dialect)``.

    Example:
        conn, table, dialect = _setup(make_sqlite_db, CLEAN_ZIP_CITY, "a.db")
    """
    db = make_sqlite_db(name, script)
    config = ConnectionConfig(id="d", dsn=f"sqlite:///{db}")
    table = discover_schema(config)[0]
    dialect = get_dialect_for(config)
    conn = get_connection(config)
    return conn, table, dialect


def _fd(fds: list[Any], determinant: str, dependent: str) -> Any:
    """Return the discovered FD for one ordered column pair.

    Args:
        fds: The discovered dependencies.
        determinant: The X column.
        dependent: The Y column.

    Returns:
        The matching :class:`FunctionalDependency`.

    Example:
        fd = _fd(fds, "zip_code", "city")
    """
    match = [f for f in fds if f.determinant == (determinant,) and f.dependent == (dependent,)]
    assert len(match) == 1, f"expected one {determinant}->{dependent} FD, got {match}"
    return match[0]


class TestFunctionalDependencyDiscovery:
    """The g1 violation ratio, hand-counted from the seeds."""

    def test_a_holding_dependency_has_zero_violations(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        conn, table, dialect = _setup(make_sqlite_db, CLEAN_ZIP_CITY, "clean.db")
        try:
            fds = discover_functional_dependencies(conn, table, dialect)
        finally:
            conn.close()

        assert _fd(fds, "zip_code", "city").violations == 0

    def test_a_violated_dependency_has_an_exact_count(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        conn, table, dialect = _setup(make_sqlite_db, VIOLATED_ZIP_CITY, "violated.db")
        try:
            fds = discover_functional_dependencies(conn, table, dialect)
        finally:
            conn.close()

        # 12345 maps to two cities: one extra (zip, city) pair over two zips.
        assert _fd(fds, "zip_code", "city").violations == 1

    def test_a_table_over_the_column_cap_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        columns = ", ".join(f"c{n} INTEGER" for n in range(16))
        script = f"CREATE TABLE wide ({columns});"
        conn, table, dialect = _setup(make_sqlite_db, script, "wide.db")
        try:
            with pytest.raises(RuleEvaluationError, match="max"):
                discover_functional_dependencies(conn, table, dialect, max_columns=15)
        finally:
            conn.close()


class TestUniqueColumnCombinationDiscovery:
    """Single- and two-column unique combinations."""

    def test_a_composite_key_is_discovered(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        conn, table, dialect = _setup(make_sqlite_db, ORDER_LINES, "lines.db")
        try:
            uccs = discover_unique_column_combinations(conn, table, dialect)
        finally:
            conn.close()

        combos = [u.columns for u in uccs]
        # (order_id, line_no) is unique across the three rows.
        assert ("order_id", "line_no") in combos

    def test_a_single_column_unique_is_discovered(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        conn, table, dialect = _setup(make_sqlite_db, ORDER_LINES, "lines2.db")
        try:
            uccs = discover_unique_column_combinations(conn, table, dialect)
        finally:
            conn.close()

        combos = [u.columns for u in uccs]
        # qty is 5, 3, 7 — distinct across the three rows, so a single-column UCC.
        assert ("qty",) in combos

    def test_a_non_unique_column_is_not_a_ucc(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        conn, table, dialect = _setup(make_sqlite_db, ORDER_LINES, "lines3.db")
        try:
            uccs = discover_unique_column_combinations(conn, table, dialect)
        finally:
            conn.close()

        combos = [u.columns for u in uccs]
        # order_id is 1, 1, 2 — a duplicate, so not unique on its own.
        assert ("order_id",) not in combos

    def test_an_empty_table_has_no_uccs(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        conn, table, dialect = _setup(
            make_sqlite_db,
            "CREATE TABLE empty_t (a INTEGER, b INTEGER);",
            "empty_ucc.db",
        )
        try:
            uccs = discover_unique_column_combinations(conn, table, dialect)
        finally:
            conn.close()

        assert uccs == []


class TestDiscoveryIntegration:
    """The profiler and suggest wire discovery in, opt-in (parity DQT-12)."""

    def test_profiler_carries_discoveries_when_opted_in(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        db = make_sqlite_db("integ.db", ORDER_LINES)
        config = ConnectionConfig(id="i", dsn=f"sqlite:///{db}")
        profiler = SqlProfiler(config, profiling=ProfilingConfig(discover_dependencies=True))
        profiles = profiler.profile_tables(discover_schema(config))

        combos = [u.columns for u in profiles[0].unique_column_combinations]
        assert ("order_id", "line_no") in combos
        assert profiles[0].functional_dependencies

    def test_profiler_default_discovers_nothing(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        db = make_sqlite_db("integ2.db", ORDER_LINES)
        config = ConnectionConfig(id="i", dsn=f"sqlite:///{db}")
        profiles = SqlProfiler(config).profile_tables(discover_schema(config))

        assert profiles[0].unique_column_combinations == []
        assert profiles[0].functional_dependencies == []

    def test_suggest_emits_unique_together_for_a_composite_ucc(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        db = make_sqlite_db("integ3.db", ORDER_LINES)
        config = ConnectionConfig(id="i", dsn=f"sqlite:///{db}")

        rules = suggest_rules(config, discover_schema(config), discover_dependencies=True)

        together = [r for r in rules if r["expression"] == "UNIQUE_TOGETHER"]
        assert any(r["params"]["columns"] == ["order_id", "line_no"] for r in together)

    def test_suggest_without_discovery_emits_no_unique_together(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        db = make_sqlite_db("integ4.db", ORDER_LINES)
        config = ConnectionConfig(id="i", dsn=f"sqlite:///{db}")

        rules = suggest_rules(config, discover_schema(config))

        assert not any(r["expression"] == "UNIQUE_TOGETHER" for r in rules)

    def test_profiler_skips_a_table_over_the_column_cap(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        columns = ", ".join(f"c{n} INTEGER" for n in range(16))
        db = make_sqlite_db("integ_wide.db", f"CREATE TABLE wide ({columns});")
        config = ConnectionConfig(id="i", dsn=f"sqlite:///{db}")
        profiler = SqlProfiler(
            config,
            profiling=ProfilingConfig(discover_dependencies=True, max_fd_columns=15),
        )
        profiles = profiler.profile_tables(discover_schema(config))

        # The wide table is skipped, not raised: profiling survives the cap,
        # its discoveries simply stay empty.
        assert profiles[0].unique_column_combinations == []
        assert profiles[0].functional_dependencies == []

    def test_suggest_cli_flag_gates_discovery(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        db = make_sqlite_db("integ_cli.db", ORDER_LINES)
        base = {
            "dsn": f"sqlite:///{db}",
            "from_store": False,
            "store": "unused.db",
            "format": None,
            "schema": None,
            "output": None,
        }

        code = _cmd_suggest_rules(argparse.Namespace(discover_dependencies=True, **base))
        assert code == 0
        assert "UNIQUE_TOGETHER" in capsys.readouterr().out

        code = _cmd_suggest_rules(argparse.Namespace(discover_dependencies=False, **base))
        assert code == 0
        assert "UNIQUE_TOGETHER" not in capsys.readouterr().out
