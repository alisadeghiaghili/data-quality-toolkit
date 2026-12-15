"""PostgreSQL exercised against a real server.

`README.md` has listed PostgreSQL as supported since the project began, and
`docs/BACKLOG.md` recorded the gap plainly: the PostgreSQL side of `read_only`
enforcement "is still untested, since there is no PostgreSQL driver or server
available in CI". That is the sharpest version of the problem this repository
exists to avoid — the tool's central safety promise, unexecuted, on the only
production-grade database it claims to support.

`docs/PROPOSAL-v1.0-roadmap.md` makes running PostgreSQL in CI a hard gate for
1.0.0 for that reason. Until these run, "supports PostgreSQL" is a claim with
no evidence behind it.

These tests skip when ``DQT_POSTGRES_TEST_DSN`` is unset, so a developer
without a server is not blocked. CI sets it, which is what makes the skip
honest rather than a way of never finding out.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import (
    ConnectionConfig,
    DQIssue,
    DQPipelineConfig,
    RuleConfig,
    RuleScope,
)
from dqt.common.storage import RunStore
from dqt.exceptions import ReadOnlyViolationError
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql.cleansing import CleansingConfig, cleanse_apply, cleanse_plan
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.profiling import SqlProfiler
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema


class _NullStore:
    """A store for calls that fail before anything is persisted.

    Example:
        cleanse_plan(config, configs, store=_NullStore())
    """

    def save_cleansing_plan(self, plan: object) -> None:
        """Discard the plan.

        Args:
            plan: Ignored.

        Returns:
            None.

        Example:
            _NullStore().save_cleansing_plan(plan)
        """


POSTGRES_DSN = os.environ.get("DQT_POSTGRES_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not POSTGRES_DSN,
    reason=(
        "DQT_POSTGRES_TEST_DSN is not set. CI sets it against a service "
        "container; set it locally to exercise the PostgreSQL dialect."
    ),
)


@pytest.fixture
def seeded_table() -> Iterator[str]:
    """Create a table with hand-counted contents, and drop it afterwards.

    Five rows. ``email`` is NULL on two of them and holds one value that does
    not match an email pattern, counted from the literal INSERT below.

    Yields:
        The name of the created table.

    Example:
        def test_something(seeded_table):
            ...
    """
    table = f"dqt_test_{uuid.uuid4().hex[:8]}"
    writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
    connection = get_connection(writable)
    try:
        cursor = connection.cursor()
        cursor.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, email TEXT)")
        cursor.execute(
            f"INSERT INTO {table} (id, email) VALUES "
            "(1, 'a@b.com'), (2, NULL), (3, 'c@d.com'), (4, NULL), (5, 'not-an-email')"
        )
        connection.commit()
    finally:
        connection.close()

    yield table

    connection = get_connection(writable)
    try:
        connection.cursor().execute(f"DROP TABLE IF EXISTS {table}")
        connection.commit()
    finally:
        connection.close()


class TestReadOnlyIsActuallyEnforced:
    """The claim that had never been executed.

    `DQT-03` sets ``SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY`` on
    a read-only PostgreSQL connection. Whether the server honours it — and
    whether DQT sends it at all on the path a caller actually takes — was
    never checked against a server.
    """

    def test_the_server_refuses_a_write_on_a_read_only_connection(self, seeded_table: str) -> None:
        """PostgreSQL itself rejects the UPDATE, not just DQT.

        This is the layer that matters. DQT's own guard can be bypassed by any
        code path that forgets to ask; a session the server has put in
        read-only mode cannot be. The assertion is that the write raises at
        the driver, with the connection opened exactly as DQT opens it.
        """
        read_only = ConnectionConfig(id="pg-ro", dsn=str(POSTGRES_DSN), read_only=True)
        connection = get_connection(read_only)
        try:
            with pytest.raises(Exception, match="read-only|read only"):
                cursor = connection.cursor()
                cursor.execute(f"UPDATE {seeded_table} SET email = 'x' WHERE id = 1")
                connection.commit()
        finally:
            connection.close()

    def test_reads_still_work_on_the_same_connection(self, seeded_table: str) -> None:
        """Read-only must not mean useless.

        A guard that also blocked profiling would be trivially safe and
        trivially pointless.
        """
        read_only = ConnectionConfig(id="pg-ro", dsn=str(POSTGRES_DSN), read_only=True)
        connection = get_connection(read_only)
        try:
            cursor = connection.cursor()
            cursor.execute(f"SELECT COUNT(*) FROM {seeded_table}")
            assert cursor.fetchone()[0] == 5
        finally:
            connection.close()

    def test_cleanse_apply_refuses_before_reaching_the_server(self, seeded_table: str) -> None:
        """DQT's own guard fires first, so the server is the second line.

        Defence in depth is the point: the application refuses to build the
        statement, and the session would refuse to run it.
        """
        read_only = ConnectionConfig(id="pg-ro", dsn=str(POSTGRES_DSN), read_only=True)
        configs = [
            CleansingConfig(
                table_name=seeded_table,
                column_name="email",
                operation="standardize",
                params={"trim": True, "case": "lower"},
            )
        ]

        class _Store:
            def save_cleansing_plan(self, plan: object) -> None: ...

            def load_cleansing_plan(self, plan_id: str) -> object:
                return self.plan

        store = _Store()
        store.plan = cleanse_plan(read_only, configs, store=store)  # type: ignore[attr-defined]

        with pytest.raises(ReadOnlyViolationError):
            cleanse_apply(store.plan.plan_id, read_only, store=store)  # type: ignore[attr-defined]


class TestTheDialectWorksAgainstTheServer:
    """Discovery, profiling and regex, against real PostgreSQL rather than SQL text."""

    def test_discovery_finds_the_seeded_table(self, seeded_table: str) -> None:
        """`INFORMATION_SCHEMA` introspection returns what was created."""
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))

        tables = {t.table_name for t in discover_schema(config)}

        assert seeded_table in tables

    def test_profiling_counts_match_the_literal_insert(self, seeded_table: str) -> None:
        """Ground truth: five rows, two NULL emails, read off the INSERT.

        The same assertion the SQLite tests make, against a different engine.
        A dialect abstraction is only worth having if both sides agree, and
        this is where that gets checked rather than assumed.
        """
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == seeded_table]

        profiles = SqlProfiler(config).profile_tables(tables)

        assert profiles[0].row_count == 5
        email = next(c for c in profiles[0].columns if c.column_name == "email")
        assert email.null_count == 2

    def test_regex_rules_use_the_native_operator(self, seeded_table: str) -> None:
        """PostgreSQL matches with ``~``, not a Python callback.

        On SQLite `DQT-04` registers a Python function invoked once per row.
        PostgreSQL has a real operator, and the dialect is supposed to use it.
        Ground truth: of the three non-NULL emails, one does not match, and
        NULLs are excluded by the predicate rather than counted as failures.
        """
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
        tables = [t for t in discover_schema(config) if t.table_name == seeded_table]
        rule = RuleConfig(
            name="email-shape",
            dimension="validity",
            severity="error",
            scope=RuleScope(table_pattern=seeded_table, column_pattern="email"),
            expression="regex",
            params={"pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"},
        )

        issues, summaries = apply_rules(
            run_id="run-pg",
            connection_config=config,
            rules=[rule],
            discovered_tables=tables,
        )

        assert summaries[0].targets_failed == 1
        assert issues[0].evidence["non_matching_count"] == 1
        # NULLs are excluded by the predicate, not counted as failures.
        assert issues[0].evidence["total_rows"] == 5

    def test_the_resolved_dialect_is_postgresql(self) -> None:
        """The registry routes a ``postgresql://`` DSN to the right dialect."""
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))

        assert get_dialect_for(config).name == "postgresql"


class TestRowIdentityOnPostgresql:
    """`NEW-M`: cleansing addresses rows by primary key here, not by ``ctid``.

    These are the assertions that could not exist before. Cleansing failed on
    PostgreSQL outright with ``UndefinedColumn: column "rowid" does not
    exist``, so nothing downstream of a connection was reachable.
    """

    def test_the_dialect_offers_no_physical_locator(self) -> None:
        """PostgreSQL reports None, and that refusal is the design.

        ``ctid`` exists and would have made the code run. It also moves on
        UPDATE and under VACUUM FULL, so a plan applied in a later process
        could address whatever now sits at the recorded position. Reporting
        None makes cleansing demand a primary key instead of silently
        corrupting a keyless table.
        """
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))

        assert get_dialect_for(config).physical_row_locator is None

    def test_discovery_reports_the_primary_key(self, seeded_table: str) -> None:
        """The key has to come from the database, and here it does.

        Ground truth: the fixture declares ``id INTEGER PRIMARY KEY``.
        """
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
        table = next(t for t in discover_schema(config) if t.table_name == seeded_table)

        assert [c.column_name for c in table.columns if c.is_primary_key] == ["id"]

    def test_a_keyless_table_is_still_discovered(self) -> None:
        """The primary-key join is a LEFT JOIN, checked against a real server.

        An inner join would hide keyless tables from discovery entirely, so
        DQT would profile a database and silently omit them -- worse than the
        defect it is here to avoid.
        """
        table_name = f"dqt_nokey_{uuid.uuid4().hex[:8]}"
        writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
        connection = get_connection(writable)
        try:
            connection.cursor().execute(f"CREATE TABLE {table_name} (a TEXT, b TEXT)")
            connection.commit()
        finally:
            connection.close()

        try:
            config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
            tables = {t.table_name for t in discover_schema(config)}

            assert table_name in tables
        finally:
            connection = get_connection(writable)
            try:
                connection.cursor().execute(f"DROP TABLE IF EXISTS {table_name}")
                connection.commit()
            finally:
                connection.close()

    def test_cleansing_a_keyless_table_refuses_and_says_why(self) -> None:
        """The error names the table and the fix, rather than failing in SQL.

        Before `NEW-M` this failed with UndefinedColumn from inside a query,
        which told a DBA nothing. Now it refuses up front and says to add a
        primary key.
        """
        table_name = f"dqt_nokey_{uuid.uuid4().hex[:8]}"
        writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
        connection = get_connection(writable)
        try:
            connection.cursor().execute(f"CREATE TABLE {table_name} (a TEXT, b TEXT)")
            connection.commit()
        finally:
            connection.close()

        try:
            configs = [
                CleansingConfig(
                    table_name=table_name,
                    column_name="a",
                    operation="standardize",
                    params={"trim": True},
                )
            ]

            with pytest.raises(ValueError, match="primary key"):
                cleanse_plan(writable, configs, store=_NullStore())
        finally:
            connection = get_connection(writable)
            try:
                connection.cursor().execute(f"DROP TABLE IF EXISTS {table_name}")
                connection.commit()
            finally:
                connection.close()


class TestProfilingAcrossPostgresqlTypes:
    """`NEW-AF`: profiling must not choke on PostgreSQL's non-numeric orderable types.

    Before this fix, ``SqlProfiler._is_text_like`` treated every
    orderable-but-not-numeric type as text, including ``timestamp``,
    ``date``, ``boolean`` and ``uuid``, and asked for ``COUNT(DISTINCT
    LOWER(TRIM(col)))`` over them. PostgreSQL has no implicit cast from any
    of those types to ``text``, so the whole table's single aggregate query
    failed outright -- and ``money``, ``boolean`` and ``uuid`` additionally
    have no ``AVG``/``MIN``/``MAX`` of their own, which raised on top of
    that. A table combining all of them, which is an ordinary production
    schema, could not be profiled at all.
    """

    @pytest.fixture
    def typed_table(self) -> Iterator[str]:
        """Create a table spanning PostgreSQL's problem types, then drop it.

        Two rows. ``price`` (money) is 10.50 and 20.25, hand-derived mean
        (10.50 + 20.25) / 2 = 15.375 -- counted from the literal INSERT
        below, not from anything DQT reports.

        Yields:
            The name of the created table.

        Example:
            def test_something(typed_table):
                ...
        """
        table = f"dqt_types_{uuid.uuid4().hex[:8]}"
        writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
        connection = get_connection(writable)
        try:
            cursor = connection.cursor()
            cursor.execute(
                f"""
                CREATE TABLE {table} (
                    id INTEGER PRIMARY KEY,
                    amount NUMERIC(10,2),
                    price MONEY,
                    flag BOOLEAN,
                    ext_id UUID,
                    created_at TIMESTAMP,
                    created_date DATE,
                    payload JSON,
                    payload_b JSONB,
                    label TEXT
                )
                """
            )
            cursor.execute(
                f"""
                INSERT INTO {table}
                    (id, amount, price, flag, ext_id, created_at, created_date,
                     payload, payload_b, label)
                VALUES
                    (1, 10.55, 10.50, TRUE,
                     'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11',
                     '2026-01-01 10:00:00', '2026-01-01',
                     '{{"a": 1}}', '{{"a": 1}}', 'Tehran'),
                    (2, 20.45, 20.25, FALSE,
                     'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a22',
                     '2026-02-01 11:00:00', '2026-02-01',
                     '{{"b": 2}}', '{{"b": 2}}', 'tehran')
                """
            )
            connection.commit()
        finally:
            connection.close()

        yield table

        connection = get_connection(writable)
        try:
            connection.cursor().execute(f"DROP TABLE IF EXISTS {table}")
            connection.commit()
        finally:
            connection.close()

    def test_a_full_run_succeeds_with_every_type_present(
        self, typed_table: str, tmp_path: Path
    ) -> None:
        """The whole point: a run over this table used to fail outright.

        Ground truth: ``price`` (money) holds 10.50 and 20.25, so its mean
        is (10.50 + 20.25) / 2 = 15.375.
        """
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
        pipeline_config = DQPipelineConfig(connection_id="pg", include_tables=[typed_table])
        store_path = tmp_path / "runs.db"

        result, _ = DQTPipeline(
            config, pipeline_config, store_path=store_path, report_dir=tmp_path
        ).run()

        assert result.status == "success"
        assert result.stage_errors == []

        store = RunStore(db_path=store_path)
        assert any(run["run_id"] == result.run_id for run in store.load_runs())

        money_metric = next(
            m for m in result.metrics if m.column_name == "price" and m.dimension == "completeness"
        )
        assert money_metric.metadata["mean_value"] == pytest.approx(15.375)


class TestReconciliationAcrossPostgresql:
    """Phase 1.2: cross-table reconciliation must hold on live PostgreSQL.

    The SQLite unit tests (``tests/unit/sql/test_reconciliation_rules.py``)
    prove the logic; this class proves the three things only a live server
    can:

    1. the one-row derived-table CROSS JOIN shape is valid SQL here — the
       shape the reconciliation compiler uses precisely to avoid NEW-P's
       zero-rows-on-empty-table trap;
    2. ``SUM`` over ``NUMERIC`` returns ``Decimal``, which must reach the
       issue evidence and survive ``json.dumps`` — the NEW-AF class of
       failure, end to end;
    3. two empty tables reconcile to a verdict (0 == 0, no issues), not an
       evaluation error.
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
        writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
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
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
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


class TestEmptyTableVerdictsAcrossPostgresql:
    """The NEW-P fix must hold on live PostgreSQL, not just in SQLite unit tests.

    ``UNIQUE_TOGETHER`` and ``FOREIGN_KEY`` compile to a one-row derived
    table since 2026-12-15. This class proves three things only a live
    server can: the new statement shape is valid SQL here, an empty table
    answers its verdict instead of an evaluation error, and the shape still
    *detects* — a row inserted after the verdict must be found, so the fix
    cannot be passing by computing nothing.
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
        writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
        connection = get_connection(writable)
        try:
            cursor = connection.cursor()
            cursor.execute(f"CREATE TABLE {parent} (id INTEGER PRIMARY KEY)")
            cursor.execute(f"INSERT INTO {parent} (id) VALUES (1), (2)")
            cursor.execute(f"CREATE TABLE {empty} (id INTEGER PRIMARY KEY, parent_id INTEGER)")
            connection.commit()
        finally:
            connection.close()

        yield parent, empty

        connection = get_connection(writable)
        try:
            for name in (empty, parent):
                connection.cursor().execute(f"DROP TABLE IF EXISTS {name}")
            connection.commit()
        finally:
            connection.close()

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
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
        return apply_rules("run-empty-pg", config, [rule], discover_schema(config))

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
        writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
        connection = get_connection(writable)
        try:
            connection.cursor().execute(f"INSERT INTO {empty} (id, parent_id) VALUES (1, 99)")
            connection.commit()
        finally:
            connection.close()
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
    """A true ``date`` column with hand-counted coverage, plus a TIMESTAMP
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
    writable = ConnectionConfig(id="pg-setup", dsn=str(POSTGRES_DSN), read_only=False)
    connection = get_connection(writable)
    try:
        cursor = connection.cursor()
        cursor.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, day DATE)")
        cursor.execute(
            f"INSERT INTO {table} (id, day) VALUES "
            "(1, '2026-05-01'), (2, '2026-05-04'), (3, '2026-05-06'), "
            "(4, '2026-05-07'), (5, '2026-05-08'), (6, '2026-05-09'), "
            "(7, '2026-05-11'), (8, '2026-05-13'), (9, '2026-05-14'), "
            "(10, '2026-05-15')"
        )
        cursor.execute(f"CREATE TABLE {table}_ts (id INTEGER PRIMARY KEY, day TIMESTAMP)")
        cursor.execute(f"INSERT INTO {table}_ts (id, day) VALUES (1, '2026-05-01 08:00:00')")
        connection.commit()
    finally:
        connection.close()

    yield table

    connection = get_connection(writable)
    try:
        connection.cursor().execute(f"DROP TABLE IF EXISTS {table}_ts")
        connection.cursor().execute(f"DROP TABLE IF EXISTS {table}")
        connection.commit()
    finally:
        connection.close()


class TestDateGapOnPostgresql:
    """The bounded walk and the strict date-only gate, against a real server.

    This is where ``SELECT DISTINCT ... LIMIT`` is proven against a live
    engine, and where the driver's real ``date`` objects meet the verdict.
    """

    def test_the_walk_finds_the_hand_counted_business_gaps(self, date_gap_table: str) -> None:
        """Ground truth from the fixture's docstring: two business days
        missing, the Saturday row present and excluded."""
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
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
            run_id="run-pg-gap",
            connection_config=config,
            rules=[rule],
            discovered_tables=tables,
        )

        assert summaries[0].targets_error == 0
        assert len(issues) == 1
        assert issues[0].evidence["missing_business_days"] == 2
        assert issues[0].evidence["missing_preview"] == ["2026-05-05", "2026-05-12"]

    def test_a_timestamp_column_is_refused_by_name(self, date_gap_table: str) -> None:
        """The settled semantics: v1 walks true date columns; a timestamp is
        a named refusal, not a silent truncation."""
        config = ConnectionConfig(id="pg", dsn=str(POSTGRES_DSN))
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
            run_id="run-pg-gap-ts",
            connection_config=config,
            rules=[rule],
            discovered_tables=tables,
        )

        assert summaries[0].targets_error == 1
        assert "timestamp" in issues[0].message.lower()
