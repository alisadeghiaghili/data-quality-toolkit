"""The set-based dedup DELETE and the streaming cursor, per dialect.

A million-row dedup is one statement the engine walks, not a walk of
statements -- and the audit log is streamed, never buffered. These pin
each dialect's shape: a row-value ``IN`` over the unique identity where
that exists, an ``EXISTS`` join where it does not, and a named
server-side cursor where PostgreSQL would otherwise buffer the whole
result client-side before the first page is seen.
"""

from __future__ import annotations

from typing import Any

from dqt.sql.dialects.postgresql import POSTGRESQL
from dqt.sql.dialects.sqlite import SQLITE
from dqt.sql.dialects.sqlserver import SQLSERVER

RANKED = 'SELECT * FROM (SELECT "id") AS dqt_ranked WHERE dqt_rank > 1'
KEYS = ['"id"']


class _FakeConnection:
    """Records the arguments a cursor is opened with.

    Example:
        connection = _FakeConnection()
        connection.cursor(name="x")
    """

    def __init__(self) -> None:
        """Start with an empty call log."""
        self.calls: list[dict[str, Any]] = []

    def cursor(self, **kwargs: Any) -> object:
        """Record the opening arguments and return a stand-in cursor.

        Args:
            **kwargs: Whatever the dialect passes to ``cursor``.

        Returns:
            An opaque stand-in; only the arguments matter here.

        Example:
            cursor = _FakeConnection().cursor()
        """
        self.calls.append(kwargs)
        return object()


class TestTheDeleteShape:
    """One statement, matched on the unique identity, per engine."""

    def test_sqlite_deletes_by_row_value_in(self) -> None:
        sql = SQLITE.delete_duplicates_sql('"t"', RANKED, KEYS)

        assert sql == (
            'DELETE FROM "t" WHERE ("id") IN (SELECT "id" FROM (' + RANKED + ") WHERE dqt_rank > 1)"
        )

    def test_postgresql_deletes_by_row_value_in(self) -> None:
        sql = POSTGRESQL.delete_duplicates_sql('"t"', RANKED, KEYS)

        assert sql == (
            'DELETE FROM "t" WHERE ("id") IN (SELECT "id" FROM (' + RANKED + ") WHERE dqt_rank > 1)"
        )

    def test_sqlserver_deletes_by_exists_join_on_identity(self) -> None:
        """No row-value IN on SQL Server: the identity joins through EXISTS."""
        sql = SQLSERVER.delete_duplicates_sql("[t]", RANKED, ["[id]"])

        assert sql.startswith("DELETE tgt FROM [t] AS tgt WHERE EXISTS")
        assert "sub.[id] = tgt.[id]" in sql
        assert "sub.dqt_rank > 1" in sql

    def test_composite_keys_quote_every_column(self) -> None:
        sql = SQLITE.delete_duplicates_sql('"t"', RANKED, ['"a"', '"b"'])

        assert 'WHERE ("a", "b") IN' in sql
        assert 'SELECT "a", "b" FROM' in sql


class TestTheStreamingCursor:
    """Pages as the engine produces them, never a buffered wall."""

    def test_postgresql_opens_a_named_server_side_cursor(self) -> None:
        connection = _FakeConnection()

        POSTGRESQL.streaming_cursor(connection)

        assert connection.calls == [{"name": "dqt_dedup_stream"}]

    def test_sqlite_and_sqlserver_step_lazily_without_ceremony(self) -> None:
        for dialect in (SQLITE, SQLSERVER):
            connection = _FakeConnection()

            dialect.streaming_cursor(connection)

            assert connection.calls == [{}]
