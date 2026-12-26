"""`revert` refuses to overwrite edits made after the plan was applied.

The disclosed gap (docs/GETTING-STARTED.md "Known gap", tracked as NEW-N in
docs/BACKLOG.md): `cleanse_apply` refuses a plan whose fingerprint no longer
matches the data, but `revert` replayed its log unconditionally. A DBA who
applied a plan, then fixed something by hand, then reverted — would have the
hand fix silently overwritten by the plan's recorded before-values. The
overwrite is the worst direction of failure: it destroys work that is not in
any log, while the revert itself reports success.

The fix mirrors the apply-side guard. Before writing anything, `revert`
checks each log entry against the live row:

- a value change must still hold the value the plan wrote (NULL-safe
  comparison, so a row edited to NULL is caught too);
- a deleted row must still be absent, because reinserting it would put a
  second copy of the row back.

Any mismatch raises :class:`~dqt.exceptions.CleansingError` and writes
nothing. These tests are the red side of the honesty-gate transcript: run
against the pre-fix tree, every "refuses" test fails because `revert`
succeeds and clobbers the edit.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from dqt.common.models import ConnectionConfig
from dqt.common.storage import RunStore
from dqt.exceptions import CleansingError
from dqt.sql._connect import get_dialect_for
from dqt.sql.cleansing import (
    CleansingConfig,
    _assert_untouched_since_apply,
    cleanse_apply,
    cleanse_plan,
    revert,
)

SEEDED = """
    CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT, city TEXT);
    INSERT INTO people (id, email, city) VALUES
        (1, 'a@b.com', 'Tehran'),
        (2, 'c@d.com', 'Tehran'),
        (3, 'e@f.com', 'Shiraz'),
        (4, NULL,      'Shiraz');
"""


@pytest.fixture
def cleansing(
    make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
) -> tuple[ConnectionConfig, RunStore, Path]:
    """Seed a database and a store.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        tmp_path: Directory for the run store.

    Returns:
        ``(connection_config, store, database_path)``.

    Example:
        config, store, path = cleansing
    """
    database = make_sqlite_db("stale_revert.db", SEEDED)
    store = RunStore(db_path=tmp_path / "runs.db")
    store.init_schema()
    return ConnectionConfig(id="d", dsn=f"sqlite:///{database}", read_only=False), store, database


def _execute(database: Path, statement: str) -> None:
    """Edit the test database directly, the way an outside actor would.

    Args:
        database: The SQLite file.
        statement: One SQL statement to run and commit.

    Returns:
        None.

    Example:
        _execute(database, "UPDATE people SET email = 'x' WHERE id = 1")
    """
    with sqlite3.connect(database) as connection:
        connection.execute(statement)
        connection.commit()


def _rows(database: Path) -> list[tuple[object, ...]]:
    """Read the table back, in key order.

    Args:
        database: The SQLite file.

    Returns:
        Every row as a tuple.

    Example:
        assert _rows(database)[0] == (1, "A@B.COM", "Tehran")
    """
    with sqlite3.connect(database) as connection:
        return [
            tuple(row)
            for row in connection.execute("SELECT id, email, city FROM people ORDER BY id")
        ]


def _standardize_plan(store: RunStore, config: ConnectionConfig):
    """Plan an upper-casing of ``people.email`` and apply it.

    Args:
        store: Run store that persists the plan.
        config: Writable connection config.

    Returns:
        The applied plan.

    Example:
        plan = _standardize_plan(store, config)
    """
    plan = cleanse_plan(
        config,
        [
            CleansingConfig(
                table_name="people",
                column_name="email",
                operation="standardize",
                params={"case": "upper"},
            )
        ],
        store=store,
    )
    cleanse_apply(plan.plan_id, config, store=store)
    return plan


def _dedupe_plan(store: RunStore, config: ConnectionConfig):
    """Plan a deduplicate on ``people.city`` (keep first) and apply it.

    Args:
        store: Run store that persists the plan.
        config: Writable connection config.

    Returns:
        The applied plan. Rows 2 and 4 are deleted by the seed data.

    Example:
        plan = _dedupe_plan(store, config)
    """
    plan = cleanse_plan(
        config,
        [
            CleansingConfig(
                table_name="people",
                column_name=None,
                operation="deduplicate",
                params={"key_columns": ["city"], "keep": "first"},
            )
        ],
        store=store,
    )
    cleanse_apply(plan.plan_id, config, store=store)
    return plan


class TestRevertRefusesStaleData:
    """Every edit made after the apply must stop the revert, not be overwritten."""

    def test_a_value_edited_after_apply_is_not_overwritten(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The headline scenario from the disclosure: hand-fix, then revert.

        Hand-counted from the seeded literal: after apply, row 1's email is
        ``A@B.COM``; the test edits it to ``handfixed@x.com``; the refused
        revert must leave that value standing.
        """
        config, store, database = cleansing
        plan = _standardize_plan(store, config)
        _execute(database, "UPDATE people SET email = 'handfixed@x.com' WHERE id = 1")

        with pytest.raises(CleansingError):
            revert(plan.plan_id, config, store=store)

        assert (1, "handfixed@x.com", "Tehran") in _rows(database)

    def test_a_row_deleted_after_apply_is_reported(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The plan's UPDATE would match nothing; say so instead of silently
        restoring three of four rows and reporting success."""
        config, store, database = cleansing
        plan = _standardize_plan(store, config)
        _execute(database, "DELETE FROM people WHERE id = 1")

        with pytest.raises(CleansingError):
            revert(plan.plan_id, config, store=store)

        assert all(row[0] != 1 for row in _rows(database))

    def test_a_value_set_to_null_after_apply_is_caught(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """NULL-safe comparison: nulling out an edited value is still an edit.

        A non-NULL-safe check would treat ``col = NULL`` as never-true and
        could miss the row entirely or, worse, accept a NULL as matching
        everything.
        """
        config, store, database = cleansing
        plan = _standardize_plan(store, config)
        _execute(database, "UPDATE people SET email = NULL WHERE id = 1")

        with pytest.raises(CleansingError):
            revert(plan.plan_id, config, store=store)

        assert (1, None, "Tehran") in _rows(database)

    def test_a_reinserted_deleted_row_is_not_duplicated(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """Deduplicate's revert is an INSERT; a row that exists again means
        reinserting would create a second copy of it."""
        config, store, database = cleansing
        plan = _dedupe_plan(store, config)
        assert [row[0] for row in _rows(database)] == [1, 3]
        _execute(
            database,
            "INSERT INTO people (id, email, city) VALUES (2, 'c@d.com', 'Tehran')",
        )

        with pytest.raises(CleansingError):
            revert(plan.plan_id, config, store=store)

        assert [row[0] for row in _rows(database)] == [1, 2, 3]

    def test_the_refusal_names_what_changed(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """A bare 'stale plan' sends the DBA hunting; name the table and row."""
        config, store, database = cleansing
        plan = _standardize_plan(store, config)
        _execute(database, "UPDATE people SET email = 'handfixed@x.com' WHERE id = 1")

        with pytest.raises(CleansingError) as excinfo:
            revert(plan.plan_id, config, store=store)

        message = str(excinfo.value)
        assert "people" in message
        assert "email" in message


class TestRevertStillWorksWhenNothingChanged:
    """The guard must not break the clean round trip — false positives here
    would make revert unusable, which is its own kind of data loss."""

    def test_an_untouched_plan_reverts_exactly(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """Value changes round-trip when the data stood still."""
        config, store, database = cleansing
        before = _rows(database)
        plan = _standardize_plan(store, config)
        applied = _rows(database)
        assert applied != before, "the cleanse changed nothing, so the revert proved nothing"

        revert(plan.plan_id, config, store=store)

        assert _rows(database) == before


class TestNullPlannedValueBranch:
    """A plan that wrote NULL is matched with a column-side ``IS NULL``.

    The branch exists because the first version bound the planned value
    twice — once for ``= ?`` and once for ``? IS NULL`` — and PostgreSQL
    cannot infer a parameter's type in the second position: the live-server
    CI failed the cleansing round trip with ``IndeterminateDatatype`` on
    $3, while SQLite and SQL Server passed. One comparison, one bind, type
    inferred from the column. These tests pin the branch's semantics
    locally, the way ``test_cleansing.py`` pins ``_resolve_identities``;
    the engine-specific half is held by the CI round trip itself, which is
    the only test that can catch a dialect's parameter-typing rules.
    """

    @staticmethod
    def _entry(after_value: object) -> dict:
        return {
            "operation": "standardize",
            "schema_name": "main",
            "table_name": "people",
            "column_name": "email",
            "row_key": {"id": 1},
            "before_value": "a@b.com",
            "after_value": after_value,
        }

    def test_a_null_planned_value_matches_a_null_column(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The column still holds what the plan wrote (NULL): no refusal."""
        config, _, database = cleansing
        _execute(database, "UPDATE people SET email = NULL WHERE id = 1")
        dialect = get_dialect_for(config)
        with sqlite3.connect(database) as connection:
            _assert_untouched_since_apply(connection.cursor(), dialect, [self._entry(None)])

    def test_a_null_planned_value_rejects_a_column_that_holds_a_value(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The column no longer holds the planned NULL: refuse."""
        config, _, database = cleansing
        dialect = get_dialect_for(config)
        entry = self._entry(None)
        with sqlite3.connect(database) as connection:
            cursor = connection.cursor()
            with pytest.raises(CleansingError):
                _assert_untouched_since_apply(cursor, dialect, [entry])

    def test_a_null_planned_value_rejects_a_deleted_row(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """The row is gone entirely: refuse, same as any vanished row."""
        config, _, database = cleansing
        _execute(database, "DELETE FROM people WHERE id = 1")
        dialect = get_dialect_for(config)
        entry = self._entry(None)
        with sqlite3.connect(database) as connection:
            cursor = connection.cursor()
            with pytest.raises(CleansingError):
                _assert_untouched_since_apply(cursor, dialect, [entry])

    def test_an_untouched_deduplicate_reverts_exactly(
        self, cleansing: tuple[ConnectionConfig, RunStore, Path]
    ) -> None:
        """Deleted rows come back, NULLs included, when nothing moved."""
        config, store, database = cleansing
        before = _rows(database)
        plan = _dedupe_plan(store, config)

        revert(plan.plan_id, config, store=store)

        assert _rows(database) == before
