"""Quarantine through the plan/apply/revert triple (Phase 1.7a).

Quarantine is the Q3 middle path: a row that fails a rule is *moved* to a
quarantine table the DBA owns — with its reason — instead of being deleted
by a tool. DQT performs no DDL (design invariant 3 stands): the destination
is created by the DBA from the generated ``quarantine_ddl`` output, and its
existence and shape are validated at *plan* time, so a missing or
incompatible destination fails before anything is written, with the exact
CREATE statement in the error.

What is under test:

- the plan names the violating rows with their full before-values and the
  evidence (destination, reason) — hand-counted from the seed;
- apply moves the rows (source loses them, destination gains them with
  reason, plan_id and a quarantine timestamp) in the existing transaction;
- revert puts every row back — including the NULLs — and empties the
  destination, through the same ``_reinsert_deleted_row`` deduplicate uses;
- the NEW-N mirror: a row that exists in the source again after apply makes
  revert refuse, because reinserting would duplicate it;
- every validation refuses at plan time with a message that says what to
  do: missing reason, missing destination (with the DDL), destination
  missing columns, unsupported expressions (1.7b names them), unknown
  columns, tables without a primary key (the destination copy loses a
  physical locator, so quarantine addresses rows by key only);
- the DDL generator emits the source columns and the three evidence
  columns in this dialect's types.

The predicate subset is NOT NULL, RANGE and CONDITIONAL_NOT_NULL (1.7a —
the expressions whose violating rows are a single portable WHERE clause)
plus, since 1.7b, UNIQUE, REFERENCE and REGEX (the extraction shapes:
UNIQUE moves every member of a duplicate group; REFERENCE moves through
the rule fragment's own violation condition, so the moved set is the
counted set by construction; REGEX through the dialect's match predicate).
The table-level expressions remain out: their verdicts are about a table,
not rows.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.common.storage import RunStore
from dqt.exceptions import CleansingError
from dqt.sql.cleansing import (
    CleansingConfig,
    cleanse_apply,
    cleanse_plan,
    quarantine_ddl,
    revert,
)
from dqt.sql.dialects.postgresql import PostgresqlDialect
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.dialects.sqlserver import SqlServerDialect
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import DiscoveredColumn, DiscoveredTable, discover_schema

SEED = """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        email TEXT,
        amount REAL,
        status TEXT,
        shipped_at TEXT
    );
    INSERT INTO orders (id, email, amount, status, shipped_at) VALUES
        (1, 'a@x.com', 10.0,  'paid',  '2026-01-01'),
        (2, NULL,      20.0,  'paid',  '2026-01-02'),
        (3, 'c@x.com', NULL,  'ship',  NULL),
        (4, NULL,      NULL,  'ship',  NULL),
        (5, 'e@x.com', 150.0, 'paid',  '2026-01-03');
"""

EVIDENCE_COLUMNS = ("dqt_quarantine_reason", "dqt_quarantined_at", "dqt_plan_id")

#: The 1.7b seed: rows 1 and 2 share 'a@x.com' (a duplicate group), row 4's
#: email is NULL, and the reference table carries one NULL row — the NULL
#: there must not make the membership predicate UNKNOWN (the trap the
#: fragment's LEFT JOIN form exists to avoid). Hand-counted facts:
#: - UNIQUE on email moves {1, 2} — every member of the duplicate group;
#:   the NULL row 4 never moves (the engine's COUNT(col) never saw it).
#: - REFERENCE (values a@x/b@x) moves {5} — 'c@x.com' is unmatched; the
#:   NULL row is not checked, not moved.
#: - REFERENCE (table ref_emails, one NULL row) moves the same {5}, and the
#:   engine's own count on the same seed is unmatched=1, checked=4 — the
#:   moved set equals the counted set by construction.
#: - REGEX '^a@' on email moves {3, 5} — the non-matching non-NULL rows;
#:   rows 1, 2 match, row 4 is excluded by the predicate's own NULL guard.
SEED_DUP = """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        email TEXT,
        amount REAL,
        status TEXT,
        shipped_at TEXT
    );
    INSERT INTO orders (id, email, amount, status, shipped_at) VALUES
        (1, 'a@x.com', 10.0, 'paid', '2026-01-01'),
        (2, 'a@x.com', 20.0, 'paid', '2026-01-02'),
        (3, 'b@x.com', 30.0, 'ship', NULL),
        (4, NULL,      40.0, 'ship', NULL),
        (5, 'c@x.com', 50.0, 'paid', '2026-01-03');
    CREATE TABLE ref_emails (email TEXT);
    INSERT INTO ref_emails (email) VALUES ('a@x.com'), ('b@x.com'), (NULL);
"""


@pytest.fixture
def quarantine_env(
    make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
) -> tuple[ConnectionConfig, RunStore, Path]:
    """Seed a database, its quarantine destination, and a store.

    The destination is created by executing the generated DDL — the same
    path a DBA takes — so the tests exercise the generator too.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        tmp_path: Directory for the run store.

    Returns:
        ``(connection_config, store, database_path)``.

    Example:
        config, store, path = quarantine_env
    """
    database = make_sqlite_db("quarantine.db", SEED)
    config = ConnectionConfig(id="q", dsn=f"sqlite:///{database}", read_only=False)
    source = next(t for t in discover_schema(config) if t.table_name == "orders")
    ddl = quarantine_ddl(SqliteDialect(), source, "orders_quarantined")
    with sqlite3.connect(database) as connection:
        # executescript: the generator's output is a batch (the copy
        # statement plus the evidence ALTERs), executed one statement at a
        # time by the drivers that require it — and as a batch here.
        connection.executescript(ddl)
    store = RunStore(db_path=tmp_path / "runs.db")
    store.init_schema()
    return config, store, database


@pytest.fixture
def quarantine_env_dup(
    make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
) -> tuple[ConnectionConfig, RunStore, Path]:
    """The 1.7b seed, destination and store — built the way the DBA builds
    it: from the generated DDL.

    Returns:
        ``(connection_config, store, database_path)``.

    Example:
        config, store, path = quarantine_env_dup
    """
    database = make_sqlite_db("quarantine_dup.db", SEED_DUP)
    config = ConnectionConfig(id="q", dsn=f"sqlite:///{database}", read_only=False)
    source = next(t for t in discover_schema(config) if t.table_name == "orders")
    ddl = quarantine_ddl(SqliteDialect(), source, "orders_quarantined")
    with sqlite3.connect(database) as connection:
        connection.executescript(ddl)
    store = RunStore(db_path=tmp_path / "runs_dup.db")
    store.init_schema()
    return config, store, database


def _rows(database: Path, table: str) -> list[tuple[Any, ...]]:
    """Read a table back, ordered by id.

    Args:
        database: The SQLite file.
        table: Table to read.

    Returns:
        Every row as a tuple.

    Example:
        assert _rows(database, "orders")
    """
    with sqlite3.connect(database) as connection:
        return [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")]


def _not_null_config(reason: str = "email must be present") -> CleansingConfig:
    """A quarantine config moving NULL-email rows.

    Args:
        reason: The evidence text recorded with every quarantined row.

    Returns:
        The config.

    Example:
        config = _not_null_config()
    """
    return CleansingConfig(
        table_name="orders",
        column_name=None,
        operation="quarantine",
        params={
            "rule": {"expression": "NOT NULL", "column": "email"},
            "reason": reason,
        },
    )


class TestThePlanApplyPath:
    """Plan names the rows; apply moves them; the log survives storage."""

    def test_the_plan_names_the_violating_rows(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """Rows 2 and 4 have NULL emails — hand-counted from the seed."""
        config, store, _ = quarantine_env
        plan = cleanse_plan(config, [_not_null_config()], store=store)
        assert [entry.row_key["id"] for entry in plan.changes] == [2, 4]
        for entry in plan.changes:
            assert entry.operation == "quarantine"
            assert entry.before_value is not None
            assert entry.before_value["email"] is None
            assert entry.after_value["reason"] == "email must be present"
            assert entry.after_value["quarantine_table"] == "orders_quarantined"

    def test_apply_moves_the_rows_with_their_evidence(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(config, [_not_null_config()], store=store)
        cleanse_apply(plan.plan_id, config, store=store)

        assert [row[0] for row in _rows(database, "orders")] == [1, 3, 5]
        quarantined = _rows(database, "orders_quarantined")
        assert [row[0] for row in quarantined] == [2, 4]
        for row in quarantined:
            # id, email, amount, status, shipped_at, reason, at, plan_id
            assert row[5] == "email must be present"
            assert row[7] == plan.plan_id
            assert row[6] is not None  # the timestamp, written at apply time

    def test_the_log_survives_the_round_trip(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The dict-shaped before/after values are storable — the NEW-U
        lesson, applied to the new operation before anyone learns it twice."""
        config, store, database = quarantine_env
        plan = cleanse_plan(config, [_not_null_config()], store=store)
        cleanse_apply(plan.plan_id, config, store=store)

        entries = store.load_cleansing_log(plan.plan_id)
        assert len(entries) == 2
        assert entries[0]["operation"] == "quarantine"
        assert entries[0]["before_value"]["email"] is None
        assert entries[0]["after_value"]["reason"] == "email must be present"

    def test_a_plan_never_writes_until_applied(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        cleanse_plan(config, [_not_null_config()], store=store)
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 3, 4, 5]
        assert _rows(database, "orders_quarantined") == []


class TestRevert:
    """The move is undone by the same log the delete would have used."""

    def test_rows_come_back_and_the_destination_empties(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(config, [_not_null_config()], store=store)
        cleanse_apply(plan.plan_id, config, store=store)

        revert(plan.plan_id, config, store=store)

        restored = _rows(database, "orders")
        assert [row[0] for row in restored] == [1, 2, 3, 4, 5]
        # Row 2's email is NULL and stays NULL: the restore writes every
        # column, the NEW-U lesson _reinsert_deleted_row already carries.
        assert restored[1][1] is None
        assert _rows(database, "orders_quarantined") == []

    def test_a_row_that_exists_again_makes_revert_refuse(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The NEW-N mirror: the plan moved row 2 out; if it is back in the
        source, reinserting would duplicate it. Refuse, before writing."""
        config, store, database = quarantine_env
        plan = cleanse_plan(config, [_not_null_config()], store=store)
        cleanse_apply(plan.plan_id, config, store=store)
        with sqlite3.connect(database) as connection:
            connection.execute(
                "INSERT INTO orders (id, email, amount, status, shipped_at) "
                "VALUES (2, 'sneaked@x.com', 20.0, 'paid', NULL)"
            )

        with pytest.raises(CleansingError, match="exists again|second copy"):
            revert(plan.plan_id, config, store=store)

        # Nothing was written by the refusal: the sneaked row is untouched.
        assert _rows(database, "orders_quarantined")[0][0] in (2, 4)


class TestPlanTimeValidation:
    """Every refusal happens before anything is written, and names the fix."""

    def _expect_refusal(
        self,
        quarantine_env: tuple[ConnectionConfig, RunStore, Path],
        config: CleansingConfig,
        match: str,
    ) -> None:
        config_, store, database = quarantine_env
        with pytest.raises(ValueError, match=match):
            cleanse_plan(config_, [config], store=store)
        # The refusal wrote nothing.
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 3, 4, 5]

    def test_a_missing_reason_is_refused(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        self._expect_refusal(
            quarantine_env,
            CleansingConfig(
                table_name="orders",
                column_name=None,
                operation="quarantine",
                params={"rule": {"expression": "NOT NULL", "column": "email"}},
            ),
            match="reason",
        )

    def test_a_missing_destination_is_refused_with_the_ddl(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The error carries the exact CREATE statement, so the fix is one
        paste away — and the destination the DBA creates is the one DQT
        validated."""
        config, store, _ = quarantine_env
        cfg = _not_null_config()
        cfg.params["quarantine_table"] = "never_created"
        with pytest.raises(ValueError, match="CREATE TABLE"):
            cleanse_plan(config, [cfg], store=store)

    def test_a_destination_missing_evidence_columns_is_refused(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE thin_quarantine (id INTEGER PRIMARY KEY, email TEXT)")
        cfg = _not_null_config()
        cfg.params["quarantine_table"] = "thin_quarantine"

        with pytest.raises(ValueError, match="dqt_quarantine_reason"):
            cleanse_plan(config, [cfg], store=store)

    def test_a_table_level_expression_is_refused_by_name(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """A table-level verdict is about a table, not rows — the refusal
        names what is supported instead of failing at query time. (1.7a
        refused UNIQUE/REFERENCE/REGEX this way too; 1.7b brought them in
        and left this shape refused.)"""
        self._expect_refusal(
            quarantine_env,
            CleansingConfig(
                table_name="orders",
                column_name=None,
                operation="quarantine",
                params={
                    "rule": {"expression": "ROW_COUNT", "min": 1},
                    "reason": "x",
                },
            ),
            match="table-level|NOT NULL",
        )

    def test_an_unknown_column_is_refused(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        self._expect_refusal(
            quarantine_env,
            CleansingConfig(
                table_name="orders",
                column_name=None,
                operation="quarantine",
                params={
                    "rule": {"expression": "NOT NULL", "column": "no_such_col"},
                    "reason": "x",
                },
            ),
            match="no_such_col",
        )

    def test_a_table_without_a_primary_key_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        """The destination copy carries columns, not a physical locator, so
        quarantine addresses rows by key only."""
        database = make_sqlite_db(
            "no_pk.db",
            "CREATE TABLE logs (msg TEXT); INSERT INTO logs VALUES ('x');",
        )
        config = ConnectionConfig(id="q", dsn=f"sqlite:///{database}", read_only=False)
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()
        with pytest.raises(ValueError, match="primary key"):
            cleanse_plan(
                config,
                [
                    CleansingConfig(
                        table_name="logs",
                        column_name=None,
                        operation="quarantine",
                        params={
                            "rule": {"expression": "NOT NULL", "column": "msg"},
                            "reason": "x",
                        },
                    )
                ],
                store=store,
            )


class TestThePredicateSubset:
    """RANGE and CONDITIONAL_NOT_NULL move exactly their violating rows."""

    def test_range_moves_only_the_out_of_range_rows(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {"expression": "RANGE", "column": "amount", "min": 0, "max": 100},
                        "reason": "amount out of range",
                    },
                )
            ],
            store=store,
        )
        # Row 5 (150.0) is above; row 3's NULL is NOT a violation (the rule
        # engine's reading: NULL is not applicable, not invalid).
        assert [entry.row_key["id"] for entry in plan.changes] == [5]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 3, 4]

    def test_conditional_not_null_moves_only_the_breaching_rows(
        self, quarantine_env: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {
                            "expression": "CONDITIONAL_NOT_NULL",
                            "column": "shipped_at",
                            "when_column": "status",
                            "when_equals": "ship",
                        },
                        "reason": "shipped orders need a date",
                    },
                )
            ],
            store=store,
        )
        # Rows 3 and 4: status 'ship' with NULL shipped_at. Row 1 is 'paid'.
        assert [entry.row_key["id"] for entry in plan.changes] == [3, 4]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 5]


class TestTheExtractionExpressions:
    """1.7b: UNIQUE, REFERENCE and REGEX move their rows — each through the
    extraction shape it was given, hand-counted from SEED_DUP."""

    def test_unique_moves_every_member_of_a_duplicate_group(
        self, quarantine_env_dup: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """Rows 1 and 2 share 'a@x.com' — both members move, because keeping
        "the first" would be an arbitrary, non-reproducible choice about
        which row survives a destructive operation. The NULL-email row 4
        never moves: the rule engine's COUNT(col) never saw it either."""
        config, store, database = quarantine_env_dup
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {"expression": "UNIQUE", "column": "email"},
                        "reason": "duplicate email",
                    },
                )
            ],
            store=store,
        )
        assert [entry.row_key["id"] for entry in plan.changes] == [1, 2]
        for entry in plan.changes:
            assert entry.before_value is not None
            assert entry.before_value["email"] == "a@x.com"
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in _rows(database, "orders")] == [3, 4, 5]
        quarantined = _rows(database, "orders_quarantined")
        assert [row[0] for row in quarantined] == [1, 2]
        for row in quarantined:
            assert row[5] == "duplicate email"

    def test_unique_revert_restores_every_member(
        self, quarantine_env_dup: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        config, store, database = quarantine_env_dup
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {"expression": "UNIQUE", "column": "email"},
                        "reason": "duplicate email",
                    },
                )
            ],
            store=store,
        )
        cleanse_apply(plan.plan_id, config, store=store)
        revert(plan.plan_id, config, store=store)
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 3, 4, 5]
        assert _rows(database, "orders_quarantined") == []

    def test_reference_list_moves_only_the_unmatched(
        self, quarantine_env_dup: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """Values a@x/b@x: row 5 ('c@x.com') is the whole violating set.
        Row 4's NULL email is not checked, not moved."""
        config, store, database = quarantine_env_dup
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {
                            "expression": "REFERENCE",
                            "column": "email",
                            "values": ["a@x.com", "b@x.com"],
                        },
                        "reason": "unknown email",
                    },
                )
            ],
            store=store,
        )
        assert [entry.row_key["id"] for entry in plan.changes] == [5]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 3, 4]

    def test_reference_table_moves_the_rows_the_engine_counts(
        self, quarantine_env_dup: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The drift guard: the moved set is the counted set *by
        construction* — the quarantine predicate is the rule fragment's own
        violation condition, over the fragment's own join. The reference
        table's NULL row must not make the predicate UNKNOWN (the trap the
        join form exists to avoid), and the engine's own counts on the same
        seed are unmatched=1, checked=4."""
        config, store, _ = quarantine_env_dup
        params = {
            "expression": "REFERENCE",
            "column": "email",
            "reference_table": "ref_emails",
            "reference_column": "email",
        }
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={"rule": params, "reason": "unknown email"},
                )
            ],
            store=store,
        )
        assert [entry.row_key["id"] for entry in plan.changes] == [5]

        engine_rule = RuleConfig(
            name="ref_check",
            dimension="validity",
            severity="error",
            scope=RuleScope(table_pattern="orders", column_pattern="email"),
            expression="REFERENCE",
            params={
                "reference_table": "ref_emails",
                "reference_column": "email",
            },
        )
        issues, _ = apply_rules("run-x", config, [engine_rule], discover_schema(config))
        assert len(issues) == 1
        assert issues[0].evidence["unmatched_count"] == len(plan.changes)
        assert issues[0].evidence["checked_rows"] == 4

    def test_regex_moves_the_non_matching_rows(
        self, quarantine_env_dup: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """'^a@' matches rows 1 and 2; the non-matching non-NULL rows 3 and
        5 move. Row 4's NULL is excluded by the dialect predicate's own
        guard — the same one the rule engine's aggregate carries."""
        config, store, database = quarantine_env_dup
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="orders",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {"expression": "REGEX", "column": "email", "pattern": "^a@"},
                        "reason": "bad email format",
                    },
                )
            ],
            store=store,
        )
        assert [entry.row_key["id"] for entry in plan.changes] == [3, 5]
        cleanse_apply(plan.plan_id, config, store=store)
        assert [row[0] for row in _rows(database, "orders")] == [1, 2, 4]


class TestTheDdlGenerator:
    """The DBA's paste-ready CREATE, in this dialect's types."""

    def test_sqlite_ddl_carries_source_and_evidence_columns(self) -> None:
        source = DiscoveredTable(
            schema_name="main",
            table_name="orders",
            columns=[],
        )
        ddl = quarantine_ddl(SqliteDialect(), source, "orders_quarantined")
        assert "CREATE TABLE" in ddl
        assert "orders_quarantined" in ddl
        for column in EVIDENCE_COLUMNS:
            assert column in ddl

    def test_each_dialect_owns_its_copy_and_alter_syntax(self) -> None:
        """The engine copies the definition (lengths, precision — a guessed
        length truncates, a guessed precision rounds money); the dialect
        owns the copy form and the ALTER form. T-SQL takes no COLUMN
        keyword and its TEXT is deprecated; SQLite and PostgreSQL do."""
        sqlite_stmts = SqliteDialect().quarantine_table_ddl('"s"', '"d"', ["a", "b", "c"])
        assert sqlite_stmts[0] == 'CREATE TABLE "d" AS SELECT * FROM "s" WHERE 1=0'
        assert len(sqlite_stmts) == 4
        assert all("ADD COLUMN" in s and "TEXT" in s for s in sqlite_stmts[1:])

        pg_stmts = PostgresqlDialect().quarantine_table_ddl('"s"', '"d"', ["a", "b", "c"])
        assert pg_stmts[0].startswith("CREATE TABLE")
        assert all("ADD COLUMN" in s and "TEXT" in s for s in pg_stmts[1:])

        ms_stmts = SqlServerDialect().quarantine_table_ddl("[s]", "[d]", ["a", "b", "c"])
        assert ms_stmts[0] == "SELECT * INTO [d] FROM [s] WHERE 1=0"
        assert len(ms_stmts) == 4
        assert all("ADD [" in s and "NVARCHAR(MAX)" in s for s in ms_stmts[1:])
        assert all("COLUMN" not in s for s in ms_stmts[1:])

    def test_the_generator_joins_the_dialect_statements_for_a_batch(self) -> None:
        source = DiscoveredTable(
            schema_name="main",
            table_name="orders",
            columns=[
                DiscoveredColumn(
                    schema_name="main",
                    table_name="orders",
                    column_name="id",
                    data_type="INTEGER",
                    nullable=False,
                    is_primary_key=True,
                ),
            ],
        )
        ddl = quarantine_ddl(SqliteDialect(), source, "q")
        assert ddl.startswith("CREATE TABLE")
        assert "AS SELECT * FROM" in ddl
        for column in EVIDENCE_COLUMNS:
            assert column in ddl
        # One statement per line, semicolon-terminated: pasteable into any
        # SQL tool, executable one at a time by any driver.
        assert ddl.endswith(";")
        assert len(ddl.split(";")) == 5  # four statements + the empty tail
