"""SQL Server exercised against a real server.

`DQT-08` shipped a SQL Server dialect whose every assertion was about SQL
text: whether ``pyodbc`` accepts the generated ODBC connection string, and
whether ``INFORMATION_SCHEMA`` returns what ``fetch_column_metadata``
expects, could only be settled against an instance. That PR said so and left
a skipped placeholder naming the gap. This file closes it.

The most important thing here is not that things work. It is that SQL Server
is the dialect where DQT's read-only promise is **weaker**, and these tests
say so out loud rather than letting the shared vocabulary imply otherwise:
``ReadOnlyEnforcement.ADVISORY`` means the ODBC access-mode hint is a request,
not a guarantee, and a write that reaches the server will land.

Skips when ``DQT_SQLSERVER_TEST_DSN`` is unset, so a developer without an
instance is not blocked. CI sets it, which is what makes the skip honest
rather than a way of never finding out.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, DQIssue, DQPipelineConfig, RuleConfig, RuleScope
from dqt.common.storage import RunStore
from dqt.exceptions import ReadOnlyViolationError
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql.cleansing import (
    CleansingConfig,
    cleanse_apply,
    cleanse_plan,
    revert,
)
from dqt.sql.dialects.base import ReadOnlyEnforcement
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.profiling import SqlProfiler
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SQLSERVER_DSN = os.environ.get("DQT_SQLSERVER_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not SQLSERVER_DSN,
    reason=(
        "DQT_SQLSERVER_TEST_DSN is not set. CI sets it against a service "
        "container; set it locally to exercise the SQL Server dialect."
    ),
)


class _NullStore:
    """A store for calls that fail before anything is persisted.

    Example:
        cleanse_plan(config, configs, store=_NullStore())
    """

    def __init__(self) -> None:
        """Start with no saved plan.

        Example:
            store = _NullStore()
        """
        self.plan: object | None = None

    def save_cleansing_plan(self, plan: object) -> None:
        """Keep the plan in memory so a test can read its id back.

        Args:
            plan: The plan to keep.

        Returns:
            None.

        Example:
            store.save_cleansing_plan(plan)
        """
        self.plan = plan

    def load_cleansing_plan(self, plan_id: str) -> object:
        """Return the plan saved by :meth:`save_cleansing_plan`.

        Args:
            plan_id: Ignored; only one plan is ever held.

        Returns:
            The saved plan.

        Example:
            plan = store.load_cleansing_plan("anything")
        """
        return self.plan


def _writable() -> ConnectionConfig:
    """Return a writable connection to the test instance.

    Returns:
        A ConnectionConfig with read_only disabled.

    Example:
        connection = get_connection(_writable())
    """
    return ConnectionConfig(id="mssql-setup", dsn=str(SQLSERVER_DSN), read_only=False)


def _execute(*statements: str) -> None:
    """Run statements on a writable connection and commit.

    Args:
        *statements: SQL to execute in order.

    Returns:
        None.

    Example:
        _execute("CREATE TABLE t (id INT)")
    """
    connection = get_connection(_writable())
    try:
        cursor = connection.cursor()
        for statement in statements:
            cursor.execute(statement)
        connection.commit()
    finally:
        connection.close()


def _emails(table: str) -> set[str]:
    """Return the non-NULL email values currently in *table*.

    Args:
        table: Table to read.

    Returns:
        The values as a set, so ordering does not enter the assertion.

    Example:
        assert _emails(seeded_table) == {"a@b.com"}
    """
    connection = get_connection(_writable())
    try:
        cursor = connection.cursor()
        cursor.execute(f"SELECT email FROM {table} WHERE email IS NOT NULL")
        return {row[0] for row in cursor.fetchall()}
    finally:
        connection.close()


@pytest.fixture
def seeded_table() -> Iterator[str]:
    """Create a keyed table with hand-counted contents, then drop it.

    Five rows. ``email`` is NULL on two of them and holds one value that is
    not an email, counted from the literal INSERT below.

    Yields:
        The name of the created table.

    Example:
        def test_something(seeded_table):
            ...
    """
    table = f"dqt_test_{uuid.uuid4().hex[:8]}"
    _execute(
        f"CREATE TABLE {table} (id INT NOT NULL PRIMARY KEY, email NVARCHAR(200) NULL)",
        f"INSERT INTO {table} (id, email) VALUES "
        "(1, 'a@b.com'), (2, NULL), (3, 'c@d.com'), (4, NULL), (5, 'not-an-email')",
    )
    yield table
    _execute(f"DROP TABLE IF EXISTS {table}")


@pytest.fixture
def keyless_table() -> Iterator[str]:
    """Create a table with no primary key, then drop it.

    Yields:
        The name of the created table.

    Example:
        def test_something(keyless_table):
            ...
    """
    table = f"dqt_nokey_{uuid.uuid4().hex[:8]}"
    _execute(f"CREATE TABLE {table} (a NVARCHAR(50) NULL, b NVARCHAR(50) NULL)")
    yield table
    _execute(f"DROP TABLE IF EXISTS {table}")


@pytest.fixture
def duplicated_table() -> Iterator[str]:
    """Create a keyed table whose ``email`` column repeats one value.

    Six rows, five of them non-NULL, with ``a@b.com`` appearing twice. So
    exactly one row duplicates another -- counted from the literal INSERT
    below, not from anything DQT reports.

    Yields:
        The name of the created table.

    Example:
        def test_something(duplicated_table):
            ...
    """
    table = f"dqt_dup_{uuid.uuid4().hex[:8]}"
    _execute(
        f"CREATE TABLE {table} (id INT NOT NULL PRIMARY KEY, email NVARCHAR(200) NULL)",
        f"INSERT INTO {table} (id, email) VALUES "
        "(1, 'a@b.com'), (2, 'a@b.com'), (3, 'c@d.com'), "
        "(4, 'e@f.com'), (5, 'g@h.com'), (6, NULL)",
    )
    yield table
    _execute(f"DROP TABLE IF EXISTS {table}")


class TestReadOnlyIsAdvisoryHereAndSaysSo:
    """SQL Server is where DQT's read-only promise is weakest.

    SQLite opens ``mode=ro`` and PostgreSQL sets the session read-only; both
    are refusals the engine makes. SQL Server's ODBC access-mode attribute is
    a hint the driver may pass along, and nothing stops a write that reaches
    the server. `DQT-08` encoded that as ``ReadOnlyEnforcement.ADVISORY``;
    these tests check the encoding is honest rather than decorative.
    """

    def test_the_dialect_reports_advisory_enforcement(self) -> None:
        """The tri-state exists so this case cannot hide behind the other two."""
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))

        assert get_dialect_for(config).read_only_enforcement is ReadOnlyEnforcement.ADVISORY

    def test_opening_read_only_warns_that_it_is_not_enforced(self) -> None:
        """A caller asking for read_only is told what they did not get.

        Opening it silently would leave someone believing they had the
        guarantee PostgreSQL gives them.
        """
        read_only = ConnectionConfig(id="mssql-ro", dsn=str(SQLSERVER_DSN), read_only=True)

        with pytest.warns(RuntimeWarning, match="not enforced"):
            get_connection(read_only).close()

    def test_the_server_does_not_block_a_write_and_that_is_the_point(
        self, seeded_table: str
    ) -> None:
        """The write succeeds, which is exactly why the warning exists.

        This is the assertion most worth having and the least comfortable.
        The same code against PostgreSQL raises; here it commits. If a future
        change ever made SQL Server enforce read-only at the server, this test
        would fail and the tri-state should be corrected -- which is the point
        of asserting a limitation rather than only documenting it.
        """
        read_only = ConnectionConfig(id="mssql-ro", dsn=str(SQLSERVER_DSN), read_only=True)
        with pytest.warns(RuntimeWarning):
            connection = get_connection(read_only)
        try:
            cursor = connection.cursor()
            cursor.execute(f"UPDATE {seeded_table} SET email = 'written' WHERE id = 1")
            connection.commit()
        finally:
            connection.close()

        verify = get_connection(_writable())
        try:
            cursor = verify.cursor()
            cursor.execute(f"SELECT email FROM {seeded_table} WHERE id = 1")
            assert cursor.fetchone()[0] == "written"
        finally:
            verify.close()

    def test_dqt_still_refuses_to_build_the_mutation(self, seeded_table: str) -> None:
        """DQT's own guard is the only line of defence here, and it holds.

        On the other two dialects this is defence in depth. On SQL Server it
        is the whole defence, which is why `DQT-05`'s application-level check
        matters more here than anywhere else.
        """
        read_only = ConnectionConfig(id="mssql-ro", dsn=str(SQLSERVER_DSN), read_only=True)
        configs = [
            CleansingConfig(
                table_name=seeded_table,
                column_name="email",
                operation="standardize",
                params={"trim": True, "case": "lower"},
            )
        ]
        store = _NullStore()
        with pytest.warns(RuntimeWarning):
            plan = cleanse_plan(read_only, configs, store=store)

        with pytest.raises(ReadOnlyViolationError):
            cleanse_apply(plan.plan_id, read_only, store=store)


class TestTheDialectWorksAgainstTheServer:
    """Everything `DQT-08` could only assert as SQL text."""

    def test_the_odbc_connection_string_is_accepted(self) -> None:
        """``pyodbc`` accepts what ``odbc_connection_string`` generates.

        This was the single largest unknown in `DQT-08`: the string was built
        and unit-tested against hand-written expectations, and never handed to
        a driver.
        """
        connection = get_connection(ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN)))
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT 1")
            assert cursor.fetchone()[0] == 1
        finally:
            connection.close()

    def test_discovery_finds_the_seeded_table(self, seeded_table: str) -> None:
        """``INFORMATION_SCHEMA`` introspection returns what was created."""
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))

        assert seeded_table in {t.table_name for t in discover_schema(config)}

    def test_discovery_reports_the_primary_key(self, seeded_table: str) -> None:
        """`NEW-M` needs the key, and this is where it comes from.

        Ground truth: the fixture declares ``id INT NOT NULL PRIMARY KEY``.
        """
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        table = next(t for t in discover_schema(config) if t.table_name == seeded_table)

        assert [c.column_name for c in table.columns if c.is_primary_key] == ["id"]

    def test_a_keyless_table_is_still_discovered(self, keyless_table: str) -> None:
        """The key join is a LEFT JOIN, verified rather than read.

        An inner join would hide every keyless table, so DQT would profile a
        database and silently omit tables.
        """
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))

        assert keyless_table in {t.table_name for t in discover_schema(config)}

    def test_profiling_counts_match_the_literal_insert(self, seeded_table: str) -> None:
        """Ground truth: five rows, two NULL emails, read off the INSERT.

        The same assertion the SQLite and PostgreSQL suites make. Three
        engines agreeing is what makes the dialect abstraction worth having;
        one engine agreeing with itself proves nothing.
        """
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == seeded_table]

        profiles = SqlProfiler(config).profile_tables(tables)

        assert profiles[0].row_count == 5
        email = next(c for c in profiles[0].columns if c.column_name == "email")
        assert email.null_count == 2

    def test_a_regex_rule_is_refused_rather_than_silently_passing(self, seeded_table: str) -> None:
        """The server did not demonstrate ``REGEXP_LIKE``, and DQT says so.

        This is the capability probe's absence path on a live server: the
        compile-time probe answers "no REGEXP_LIKE" (the 2022 container:
        error 195), and the named refusal is what the caller sees.
        Reporting zero violations would be a false clean bill of health --
        the same defect `DQT-04` fixed on SQLite, where `regex` rules
        evaluated against a function that did not exist.
        """
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == seeded_table]
        rule = RuleConfig(
            name="email-shape",
            dimension="validity",
            severity="error",
            scope=RuleScope(table_pattern=seeded_table, column_pattern="email"),
            expression="regex",
            params={"pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"},
        )

        issues, _ = apply_rules(
            run_id="run-mssql",
            connection_config=config,
            rules=[rule],
            discovered_tables=tables,
        )

        assert any("regular-expression" in issue.message.lower() for issue in issues)


class TestCleansingRoundTripsOnSqlServer:
    """`NEW-M` in practice: rows addressed by primary key, on a third engine."""

    def test_plan_apply_and_revert_restore_the_original_values(
        self, seeded_table: str, tmp_path: Path
    ) -> None:
        """The change lands and comes back, addressed by the primary key.

        Ground truth: three of the five seeded rows have a non-NULL email and
        all three are lowercase, so upper-casing changes exactly three. The
        two NULLs are skipped by the ``IS NOT NULL`` guard.

        Before `NEW-M` none of this was reachable on SQL Server -- cleansing
        died at its first query looking for ``rowid``.
        """
        config = _writable()
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()
        configs = [
            CleansingConfig(
                table_name=seeded_table,
                column_name="email",
                operation="standardize",
                params={"trim": True, "case": "upper"},
            )
        ]

        plan = cleanse_plan(config, configs, store=store)

        assert len(plan.changes) == 3
        # Addressed by the key the database maintains, not a disk position.
        assert all(change.row_key.keys() == {"id"} for change in plan.changes)

        cleanse_apply(plan.plan_id, config, store=store)
        assert _emails(seeded_table) == {"A@B.COM", "C@D.COM", "NOT-AN-EMAIL"}

        revert(plan.plan_id, config, store=store)
        assert _emails(seeded_table) == {"a@b.com", "c@d.com", "not-an-email"}

    def test_cleansing_a_keyless_table_refuses_and_says_why(self, keyless_table: str) -> None:
        """No key and no stable locator, so DQT refuses up front.

        SQL Server's ``%%physloc%%`` is a physical address that moves, so the
        dialect reports no locator at all. The error names the table and the
        fix instead of failing inside a query.
        """
        configs = [
            CleansingConfig(
                table_name=keyless_table,
                column_name="a",
                operation="standardize",
                params={"trim": True},
            )
        ]

        config = _writable()
        store = _NullStore()
        with pytest.raises(ValueError, match="primary key"):
            cleanse_plan(config, configs, store=store)


class TestTheApproximateDistinctOptionRunsHere:
    """SQL Server is the only dialect with a native estimating form.

    The unit suite asserts the *text* ``approximate_distinct_expression``
    hands back, because it has no SQL Server to run it against. Whether the
    server accepts that text inside DQT's generated aggregate is a different
    question, and only an instance can answer it -- the same gap `DQT-08`
    left for the connection string and `INFORMATION_SCHEMA`.
    """

    def _unique_rule(self, table: str, *, approximate: bool) -> RuleConfig:
        """Build a UNIQUE rule on *table*'s ``email`` column.

        Args:
            table: Table to scope the rule to.
            approximate: Whether the rule asks for an estimate.

        Returns:
            A RuleConfig.

        Example:
            rule = self._unique_rule("t", approximate=True)
        """
        return RuleConfig(
            name="unique-email",
            dimension="uniqueness",
            severity="error",
            scope=RuleScope(table_pattern=table, column_pattern="email"),
            expression="UNIQUE",
            params={"approximate": approximate},
        )

    def _run(self, table: str, *, approximate: bool) -> list[DQIssue]:
        """Evaluate the UNIQUE rule against the live instance.

        Args:
            table: Table to scope the rule to.
            approximate: Whether the rule asks for an estimate.

        Returns:
            The issues raised.

        Example:
            issues = self._run("t", approximate=False)
        """
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == table]
        issues, _ = apply_rules(
            run_id="run-mssql-approx",
            connection_config=config,
            rules=[self._unique_rule(table, approximate=approximate)],
            discovered_tables=tables,
        )
        return issues

    def test_the_exact_path_counts_the_duplicate(self, duplicated_table: str) -> None:
        """Ground truth: ``a@b.com`` appears twice, so one row is a duplicate.

        The control. If this disagreed with the literal INSERT there would be
        no point asking whether the estimate agrees with it.
        """
        issues = self._run(duplicated_table, approximate=False)

        assert issues[0].evidence["duplicate_extra_rows"] == 1
        assert issues[0].evidence["approximate"] is False

    def test_the_server_accepts_approx_count_distinct(self, duplicated_table: str) -> None:
        """The estimating form runs, and the evidence admits it is one.

        The value is deliberately not asserted exactly. Microsoft documents
        ``APPROX_COUNT_DISTINCT`` as within 2% of the true cardinality at 97%
        probability, and an approximation that happens to be exact on six
        rows is not something DQT is entitled to promise. What is being
        settled here is that the server accepts the expression inside DQT's
        generated aggregate and returns a number -- ``APPROX_COUNT_DISTINCT``
        arrived in SQL Server 2019, so on an older instance this is where a
        syntax error would surface rather than in production.
        """
        issues = self._run(duplicated_table, approximate=True)

        assert issues, "the duplicate should still be found via the estimate"
        assert issues[0].evidence["approximate"] is True
        assert isinstance(issues[0].evidence["duplicate_extra_rows"], int)
        assert issues[0].evidence["duplicate_extra_rows"] > 0

    def test_the_two_paths_agree_at_this_size(self, duplicated_table: str) -> None:
        """Pinned as a sanity check, not as a promise about the algorithm.

        On six rows HyperLogLog's sparse representation is exact in practice.
        This asserts that DQT is wiring the estimate into the same arithmetic
        as the exact count -- a wrong subtraction would show up as a wildly
        different number, which is what this catches. It is not a claim that
        an estimate equals an exact count in general; the test above is
        deliberately the loose one.
        """
        exact = self._run(duplicated_table, approximate=False)
        estimated = self._run(duplicated_table, approximate=True)

        assert (
            estimated[0].evidence["duplicate_extra_rows"]
            == exact[0].evidence["duplicate_extra_rows"]
        )


class TestProfilingAcrossSqlServerTypes:
    """`NEW-AF`: profiling must not choke on SQL Server's problem types.

    Four defects, all reproduced live on this SQL Server 2022 instance and
    fixed together: ``MIN``/``MAX`` over ``bit`` raised ``Msg 8117``; a bare
    ``AVG`` over an ``int`` column truncated towards the integer and could
    overflow its accumulator once the sum passed the ``int`` range (``Msg
    8115``); ``COUNT(DISTINCT ...)`` was asked of ``xml``, which has no
    equality operator (``Msg 8117``); and the raw distinct count ran under
    the column's own default, case-insensitive collation, so two
    differently-spelt values were already indistinguishable to it and
    consistency reported a false ``1.0``.
    """

    @pytest.fixture
    def typed_table(self) -> Iterator[str]:
        """Create a table spanning SQL Server's problem types, then drop it.

        Two rows. ``big_int`` is ``2000000000`` on both, whose sum
        (4000000000) overflows the ``int`` range that a bare ``AVG``
        accumulates in -- hand-derived mean 2000000000.0. ``small_int`` is 1
        and 2, hand-derived mean 1.5. ``amount`` (decimal) is 10.55 and
        20.45, mean 15.50; ``price`` (money) is 10.50 and 20.25, mean
        15.375. ``name`` holds ``N'Tehran'`` and ``N'tehran'`` under the
        default (case-insensitive) collation.

        Yields:
            The name of the created table.

        Example:
            def test_something(typed_table):
                ...
        """
        table = f"dqt_types_{uuid.uuid4().hex[:8]}"
        _execute(
            f"""
            CREATE TABLE {table} (
                id INT NOT NULL PRIMARY KEY,
                amount DECIMAL(10,2),
                price MONEY,
                flag BIT,
                big_int INT,
                small_int INT,
                start_date DATE,
                created_at DATETIME2,
                external_id UNIQUEIDENTIFIER,
                name NVARCHAR(200),
                payload XML
            )
            """,
            f"""
            INSERT INTO {table}
                (id, amount, price, flag, big_int, small_int, start_date,
                 created_at, external_id, name, payload)
            VALUES
                (1, 10.55, 10.50, 1, 2000000000, 1, '2026-01-01',
                 '2026-01-01T10:00:00', NEWID(), N'Tehran', '<a/>'),
                (2, 20.45, 20.25, 0, 2000000000, 2, '2026-02-01',
                 '2026-02-01T11:00:00', NEWID(), N'tehran', '<b/>')
            """,
        )
        yield table
        _execute(f"DROP TABLE IF EXISTS {table}")

    def test_a_full_run_succeeds_with_every_type_present(
        self, typed_table: str, tmp_path: Path
    ) -> None:
        """The whole point: a run over this table used to fail outright.

        Ground truth, hand-derived from the fixture's literal INSERT:
        ``big_int`` mean = 2000000000.0 (the sum overflows a bare ``int``
        accumulator; the cast through ``FLOAT`` does not); ``small_int``
        mean = (1 + 2) / 2 = 1.5; ``name``'s exact distinct count is 2
        (``'Tehran'`` and ``'tehran'`` differ byte-for-byte) and its folded
        distinct count is 1, so consistency = 1 / 2 = 0.5 -- not the false
        ``1.0`` the column's own case-insensitive collation would report.
        """
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        pipeline_config = DQPipelineConfig(connection_id="mssql", include_tables=[typed_table])
        store_path = tmp_path / "runs.db"

        result, _ = DQTPipeline(
            config, pipeline_config, store_path=store_path, report_dir=tmp_path
        ).run()

        assert result.status == "success"
        assert result.stage_errors == []

        store = RunStore(db_path=store_path)
        assert any(run["run_id"] == result.run_id for run in store.load_runs())

        def _completeness_metric(column_name: str):
            return next(
                m
                for m in result.metrics
                if m.column_name == column_name and m.dimension == "completeness"
            )

        assert _completeness_metric("big_int").metadata["mean_value"] == pytest.approx(
            2_000_000_000.0
        )
        assert _completeness_metric("small_int").metadata["mean_value"] == pytest.approx(1.5)

        consistency = next(
            m for m in result.metrics if m.column_name == "name" and m.dimension == "consistency"
        )
        assert consistency.score == pytest.approx(0.5)
        assert consistency.metadata["distinct_count"] == 2
        assert consistency.metadata["normalized_distinct_count"] == 1


class TestReconciliationAcrossSqlServer:
    """Phase 1.2: cross-table reconciliation must hold on live SQL Server.

    The mirror of ``TestReconciliationAcrossPostgresql`` in
    ``test_postgresql.py``, proving the same three things on T-SQL: the
    one-row derived-table CROSS JOIN shape is valid here, ``SUM`` over
    ``NUMERIC`` returns ``Decimal`` and survives the evidence path, and
    empty tables reconcile to a verdict rather than an error (NEW-P's trap,
    avoided by the compiler's statement shape).
    """

    @pytest.fixture
    def recon_tables(self) -> Iterator[tuple[str, str, str]]:
        """Create a primary, a differing reference and an empty table.

        Primary: (1, 10.55), (2, 20.45) — SUM 31.00, COUNT 2, hand-derived
        from the INSERT below. Reference: those two rows plus (3, 5.00) —
        SUM 36.00, COUNT 3. The gaps are 5.00 in sum and 1 in count.

        Yields:
            ``(primary, reference, empty)`` table names, dropped after.

        Example:
            def test_something(recon_tables):
                primary, reference, empty = recon_tables
        """
        primary = f"dqt_recon_{uuid.uuid4().hex[:8]}"
        reference = f"{primary}_ref"
        empty = f"{primary}_empty"
        writable = ConnectionConfig(id="mssql-setup", dsn=str(SQLSERVER_DSN), read_only=False)
        connection = get_connection(writable)
        try:
            cursor = connection.cursor()
            for name in (primary, reference, empty):
                cursor.execute(
                    f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, amount NUMERIC(10,2))"
                )
            cursor.execute(f"INSERT INTO {primary} (id, amount) VALUES (1, 10.55), (2, 20.45)")
            cursor.execute(
                f"INSERT INTO {reference} (id, amount) VALUES (1, 10.55), (2, 20.45), (3, 5.00)"
            )
            connection.commit()
        finally:
            connection.close()

        yield primary, reference, empty

        connection = get_connection(writable)
        try:
            for name in (primary, reference, empty):
                connection.cursor().execute(f"DROP TABLE IF EXISTS {name}")
            connection.commit()
        finally:
            connection.close()

    def _run_rule(
        self, expression: str, params: dict[str, object], table: str
    ) -> tuple[list[DQIssue], list[Any]]:
        """Evaluate one reconciliation rule against the live server.

        Args:
            expression: ROW_COUNT_MATCH or AGGREGATE_MATCH.
            params: The rule's parameters.
            table: The target table name.

        Returns:
            The issues and per-rule summaries.

        Example:
            issues, runs = self._run_rule("ROW_COUNT_MATCH", {...}, "t")
        """
        rule = RuleConfig(
            name=f"recon_{expression.lower()}",
            dimension="consistency",
            severity="error",
            scope=RuleScope(table_pattern=table),
            expression=expression,
            params=params,
        )
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        return apply_rules("run-recon", config, [rule], discover_schema(config))

    def test_a_count_mismatch_is_reported_with_json_safe_evidence(
        self, recon_tables: tuple[str, str, str]
    ) -> None:
        primary, reference, _ = recon_tables
        issues, runs = self._run_rule("ROW_COUNT_MATCH", {"reference_table": reference}, primary)
        assert runs[0].targets_checked == 1
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["primary_value"] == 2
        assert evidence["reference_value"] == 3
        assert evidence["difference"] == 1
        assert json.dumps(evidence)

    def test_an_absolute_tolerance_covers_the_live_gap(
        self, recon_tables: tuple[str, str, str]
    ) -> None:
        primary, reference, _ = recon_tables
        issues, _ = self._run_rule(
            "ROW_COUNT_MATCH", {"reference_table": reference, "tolerance": 1}, primary
        )
        assert issues == []

    def test_a_decimal_sum_carries_its_exact_value(
        self, recon_tables: tuple[str, str, str]
    ) -> None:
        """SUM over NUMERIC arrives as Decimal; the evidence coerces it to
        the exact decimal string. "31.00", not 31.0: the trailing zeros are
        the column's scale, and losing them would lose information."""
        primary, reference, _ = recon_tables
        issues, _ = self._run_rule(
            "AGGREGATE_MATCH",
            {"reference_table": reference, "column": "amount", "aggregate": "SUM"},
            primary,
        )
        assert len(issues) == 1
        evidence = issues[0].evidence
        assert evidence["primary_value"] == "31.00"
        assert evidence["reference_value"] == "36.00"
        assert evidence["difference"] == "5.00"
        assert json.dumps(evidence)

    def test_identical_tables_agree_on_every_rung(self, recon_tables: tuple[str, str, str]) -> None:
        primary, _, _ = recon_tables
        issues, _ = self._run_rule("ROW_COUNT_MATCH", {"reference_table": primary}, primary)
        assert issues == []
        issues, _ = self._run_rule(
            "AGGREGATE_MATCH",
            {"reference_table": primary, "column": "amount", "aggregate": "SUM"},
            primary,
        )
        assert issues == []

    def test_empty_tables_reconcile_to_a_verdict(self, recon_tables: tuple[str, str, str]) -> None:
        """NEW-P's trap, avoided: the derived-table shape answers even when
        the table is empty — 0 == 0 is a finding, not a crash."""
        _, _, empty = recon_tables
        issues, runs = self._run_rule("ROW_COUNT_MATCH", {"reference_table": empty}, empty)
        assert runs[0].targets_error == 0
        assert issues == []


class TestEmptyTableVerdictsAcrossSqlServer:
    """The NEW-P fix must hold on live SQL Server, not just in SQLite unit tests.

    The mirror of ``TestEmptyTableVerdictsAcrossPostgresql``: ``UNIQUE_TOGETHER``
    and ``FOREIGN_KEY`` compile to a one-row derived table since 2026-12-15,
    and T-SQL is the dialect where the old scalar-subquery shape was most
    likely to break silently — bracket quoting, ``TOP``-less aggregates and
    the anti-join all had to survive the move into the FROM clause. An empty
    table answers its verdict, and a row inserted afterwards is still found.
    """

    @pytest.fixture
    def parent_and_empty(self) -> Iterator[tuple[str, str]]:
        """Create a two-row parent and an empty child, drop both afterwards.

        Yields:
            ``(parent, empty)`` table names.

        Example:
            def test_something(parent_and_empty):
                parent, empty = parent_and_empty
        """
        parent = f"dqt_parent_{uuid.uuid4().hex[:8]}"
        empty = f"{parent}_empty"
        _execute(
            f"CREATE TABLE {parent} (id INT NOT NULL PRIMARY KEY)",
            f"INSERT INTO {parent} (id) VALUES (1), (2)",
            f"CREATE TABLE {empty} (id INT NOT NULL PRIMARY KEY, parent_id INT NULL)",
        )
        yield parent, empty
        _execute(f"DROP TABLE IF EXISTS {empty}", f"DROP TABLE IF EXISTS {parent}")

    def _run_rule(
        self, expression: str, params: dict[str, object], table: str
    ) -> tuple[list[DQIssue], list[Any]]:
        """Evaluate one table-level rule against the live server.

        Args:
            expression: UNIQUE_TOGETHER or FOREIGN_KEY.
            params: The rule's parameters.
            table: The target table name.

        Returns:
            The issues and per-rule summaries.

        Example:
            issues, runs = self._run_rule("FOREIGN_KEY", {...}, "t")
        """
        rule = RuleConfig(
            name=f"tbl_{expression.lower()}",
            dimension=(
                "uniqueness" if expression == "UNIQUE_TOGETHER" else "referential_integrity"
            ),
            severity="error",
            scope=RuleScope(table_pattern=table),
            expression=expression,
            params=params,
        )
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        return apply_rules("run-empty-mssql", config, [rule], discover_schema(config))

    def test_unique_together_on_an_empty_table_is_a_verdict(
        self, parent_and_empty: tuple[str, str]
    ) -> None:
        """Zero rows, zero duplicated combinations: a pass, not an error."""
        _, empty = parent_and_empty
        issues, runs = self._run_rule("UNIQUE_TOGETHER", {"columns": ["id", "parent_id"]}, empty)
        assert runs[0].targets_error == 0
        assert issues == []

    def test_foreign_key_on_an_empty_table_is_a_verdict(
        self, parent_and_empty: tuple[str, str]
    ) -> None:
        """Zero child rows, zero orphans: a pass — the populated parent is
        the point, the emptiness that matters is the checked table's."""
        parent, empty = parent_and_empty
        issues, runs = self._run_rule(
            "FOREIGN_KEY",
            {"columns": ["parent_id"], "references_table": parent, "references_columns": ["id"]},
            empty,
        )
        assert runs[0].targets_error == 0
        assert issues == []

    def test_the_shape_still_detects_an_orphan_inserted_afterwards(
        self, parent_and_empty: tuple[str, str]
    ) -> None:
        """The fix must not pass by computing nothing: one orphan row
        inserted into the empty table is found, with its hand-derived count."""
        parent, empty = parent_and_empty
        _execute(f"INSERT INTO {empty} (id, parent_id) VALUES (1, 99)")
        issues, runs = self._run_rule(
            "FOREIGN_KEY",
            {"columns": ["parent_id"], "references_table": parent, "references_columns": ["id"]},
            empty,
        )
        assert runs[0].targets_error == 0
        assert len(issues) == 1
        assert issues[0].evidence["orphan_rows"] == 1


@pytest.fixture
def date_gap_table() -> Iterator[str]:
    """A true ``date`` column with hand-counted coverage, plus a ``datetime2``
    sibling the strict gate must refuse; both dropped afterwards.

    Span 2026-05-01 (Fri) .. 2026-05-15 (Fri) = 15 days; weekends inside:
    05-02, 05-03, 05-09, 05-10 (4); business days 11. Rows present: every
    business day except 05-05 and 05-12, plus Saturday 05-09 (a weekend
    that HAS data). Hand-derived: ``exclude_weekends`` -> missing = 11
    business - 9 present-business = 2 -> {05-05, 05-12}; no exclusions ->
    15 span - 10 present = 5.

    Yields:
        The name of the created date table.

    Example:
        def test_something(date_gap_table):
            ...
    """
    table = f"dqt_gap_{uuid.uuid4().hex[:8]}"
    _execute(
        f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, day DATE)",
        f"INSERT INTO {table} (id, day) VALUES "
        "(1, '2026-05-01'), (2, '2026-05-04'), (3, '2026-05-06'), "
        "(4, '2026-05-07'), (5, '2026-05-08'), (6, '2026-05-09'), "
        "(7, '2026-05-11'), (8, '2026-05-13'), (9, '2026-05-14'), "
        "(10, '2026-05-15')",
        f"CREATE TABLE {table}_ts (id INTEGER PRIMARY KEY, day DATETIME2)",
        f"INSERT INTO {table}_ts (id, day) VALUES (1, '2026-05-01T08:00:00')",
    )

    yield table

    _execute(f"DROP TABLE IF EXISTS {table}_ts", f"DROP TABLE IF EXISTS {table}")


class TestDateGapOnSqlServer:
    """The bounded walk and the strict date-only gate, against a real server.

    This is where ``SELECT DISTINCT TOP (n)`` is proven against a live
    engine — the composition no shared string suffix could carry — and
    where the driver's real ``date`` objects meet the verdict.
    """

    def test_the_walk_finds_the_hand_counted_business_gaps(self, date_gap_table: str) -> None:
        """Ground truth from the fixture's docstring: two business days
        missing, the Saturday row present and excluded."""
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == date_gap_table]
        rule = RuleConfig(
            name="coverage",
            dimension="timeliness",
            severity="error",
            scope=RuleScope(table_pattern=date_gap_table),
            expression="DATE_GAP",
            params={"column": "day", "exclude_weekends": True},
        )

        issues, summaries = apply_rules(
            run_id="run-mssql-gap",
            connection_config=config,
            rules=[rule],
            discovered_tables=tables,
        )

        assert summaries[0].targets_error == 0
        assert len(issues) == 1
        assert issues[0].evidence["missing_business_days"] == 2
        assert issues[0].evidence["missing_preview"] == ["2026-05-05", "2026-05-12"]

    def test_a_datetime2_column_is_refused_by_name(self, date_gap_table: str) -> None:
        """The settled semantics: v1 walks true date columns; a datetime is
        a named refusal, not a silent truncation."""
        config = ConnectionConfig(id="mssql", dsn=str(SQLSERVER_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == f"{date_gap_table}_ts"]
        rule = RuleConfig(
            name="coverage-ts",
            dimension="timeliness",
            severity="error",
            scope=RuleScope(table_pattern=f"{date_gap_table}_ts"),
            expression="DATE_GAP",
            params={"column": "day"},
        )

        issues, summaries = apply_rules(
            run_id="run-mssql-gap-ts",
            connection_config=config,
            rules=[rule],
            discovered_tables=tables,
        )

        assert summaries[0].targets_error == 1
        assert "datetime2" in issues[0].message.lower()
