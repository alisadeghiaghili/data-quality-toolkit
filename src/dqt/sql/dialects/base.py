"""
dqt.sql.dialects.base
=====================

The :class:`Dialect` protocol — DQT's single declaration of everything that
varies between one relational database and another — plus the small set of
ANSI-common SQL builders that concrete dialects share rather than each
re-implementing.

Why a protocol rather than a base class. A protocol lets the modules that
*use* a dialect (``rules.py``, ``schema_discovery.py``, ``profiling.py``)
depend on the shape of a dialect without importing any concrete dialect and
therefore without importing any database driver. Concrete dialects are
adapters; they may import drivers, and they do so lazily, inside the method
that needs one, so that ``import dqt`` never requires ``psycopg`` or
``pyodbc`` to be installed.

What deliberately is *not* here. This protocol describes single-statement
SQL construction and connection opening. It does not describe query
*planning* — how many statements a caller issues, or whether several column
statistics are folded into one scan — because that is the calling module's
decision, not the database's. :meth:`Dialect.select_aggregates_sql` takes a
*sequence* of expressions precisely so a future single-pass profiler can pass
one expression per column per statistic and get one query per table, without
this protocol changing at all.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from dqt.common.models import ConnectionConfig


@dataclass(frozen=True, slots=True)
class ForeignKeyMetadata:
    """One foreign-key constraint as a dialect reports it.

    The adapter-layer row shape returned by
    :meth:`Dialect.fetch_foreign_keys`, deliberately not the domain's
    :class:`~dqt.sql.schema_discovery.DiscoveredForeignKey` -- having an
    adapter build a domain object would point the dependency outward.

    A composite key is **one** of these carrying several column pairs, not
    several carrying one each. Engines report the columns separately and
    every one of them requires regrouping; doing that regrouping in the
    dialect means the domain never sees the split form and cannot
    accidentally treat half a key as a whole one.

    Attributes:
        schema_name: Schema of the referencing table.
        table_name: The referencing (child) table.
        columns: Referencing columns, in key order.
        referenced_schema: Schema of the referenced table.
        referenced_table: The referenced (parent) table.
        referenced_columns: Referenced columns, aligned by position with
            *columns*.
        constraint_name: The constraint's name where the engine reports one.

    Example:
        key = ForeignKeyMetadata(
            schema_name="main",
            table_name="orders",
            columns=("customer_id",),
            referenced_schema="main",
            referenced_table="customers",
            referenced_columns=("id",),
            constraint_name="",
        )
    """

    schema_name: str
    table_name: str
    columns: tuple[str, ...]
    referenced_schema: str
    referenced_table: str
    referenced_columns: tuple[str, ...]
    constraint_name: str = ""


class ReadOnlyEnforcement(Enum):
    """How strongly a dialect can hold a connection to ``read_only=True``.

    DQT's read-only guarantee (`DQT-03`) is layered: an application-level
    refusal in :func:`dqt.sql.cleansing.apply_cleansing`, plus a
    connection-level control applied when the connection is opened. This
    enum records how strong the *second* layer actually is on a given
    database, so that a weaker one is stated rather than assumed.

    Attributes:
        DRIVER_ENFORCED: A write through the connection fails at the driver
            or the server, not merely by DQT's own convention. SQLite
            (``file:...?mode=ro``) and PostgreSQL (a read-only session)
            are both in this class.
        ADVISORY: The dialect offers no mechanism that makes a write fail.
            The connection is opened with whatever read-only *hint* the
            driver accepts, but the guarantee rests on DQT's own refusal
            plus the privileges of the login the operator supplies.

    Example:
        from dqt.sql.dialects import SQLITE, SQLSERVER
        from dqt.sql.dialects.base import ReadOnlyEnforcement

        assert SQLITE.read_only_enforcement is ReadOnlyEnforcement.DRIVER_ENFORCED
        assert SQLSERVER.read_only_enforcement is ReadOnlyEnforcement.ADVISORY
    """

    DRIVER_ENFORCED = "driver_enforced"
    ADVISORY = "advisory"


@dataclass(frozen=True, slots=True)
class ReadOnlyProbeResult:
    """What a dialect's read-only probe found about one open connection.

    An ``ADVISORY`` dialect cannot make a write fail at the driver or the
    server, so its read-only guarantee rests on the login's privileges. The
    probe asks the server what the login may actually write and reports the
    finding, so a caller learns whether *this* connection is protected
    rather than being told the same blanket warning every time.

    Attributes:
        server_side_enforced: ``True`` only when the probe verified that the
            login holds no write permission in the audited scope. A probe
            that cannot cover every grant path must not claim more than its
            scope, and ``details`` says what was audited.
        details: Human-readable finding, safe to embed in a warning message.
            It names what was found, and what the probe does not cover.

    Example:
        result = ReadOnlyProbeResult(True, "no write permissions found")
        assert result.server_side_enforced is True
    """

    server_side_enforced: bool
    details: str


@dataclass(frozen=True, slots=True)
class ColumnMetadata:
    """One column as reported by a dialect's introspection query.

    This is the adapter-layer row shape returned by
    :meth:`Dialect.fetch_column_metadata`. It deliberately is *not*
    :class:`~dqt.sql.schema_discovery.DiscoveredColumn`: that type belongs to
    the domain layer, and having an adapter build it would point the
    dependency outward. :func:`~dqt.sql.schema_discovery.discover_schema`
    maps these rows into the domain objects.

    Attributes:
        schema_name: Schema the column's table lives in. Dialects that have
            no real schema concept report their conventional stand-in
            (SQLite reports ``"main"``).
        table_name: Table the column belongs to.
        column_name: Column name, exactly as the database reports it.
        is_primary_key: Whether the column is part of the primary key.
        data_type: Database-reported type name, uppercased or lowercased
            exactly as the database returns it — DQT does not normalise it.
        nullable: ``True`` when the column accepts ``NULL``.

    Example:
        column = ColumnMetadata(
            schema_name="main",
            table_name="customers",
            column_name="email",
            data_type="TEXT",
            nullable=True,
        )
        assert column.nullable is True
    """

    schema_name: str
    table_name: str
    column_name: str
    data_type: str
    nullable: bool
    is_primary_key: bool = False


@runtime_checkable
class Dialect(Protocol):
    """Everything DQT needs to know about one relational database.

    A dialect is the single authority for its database: identifier quoting,
    the read-only connection incantation, bind-parameter style, catalogue
    introspection, aggregate and row-limited query construction, regular
    expression matching, and approximate-distinct support. No module outside
    ``dqt.sql.dialects`` may branch on the database in use; it asks a
    dialect instead.

    Attributes:
        name: Canonical dialect name (``"sqlite"``, ``"postgresql"``,
            ``"sqlserver"``). This is the key used by
            :func:`dqt.sql.dialects.get_dialect_by_name`.
        physical_row_locator: Row-address expression for keyless tables,
            or None where the dialect has none that is stable.
        parameter_placeholder: The DBAPI bind-parameter placeholder this
            database's driver expects — ``"?"`` for ``qmark`` drivers,
            ``"%s"`` for ``pyformat``/``format`` drivers. Literal values
            must always reach SQL through a placeholder, never through
            string interpolation.
        read_only_enforcement: How strongly :meth:`connect` can hold a
            ``read_only=True`` connection — see :class:`ReadOnlyEnforcement`.

    Example:
        from dqt.sql.dialects import get_dialect

        dialect = get_dialect("sqlite:///dev.db")
        assert dialect.name == "sqlite"
        assert dialect.parameter_placeholder == "?"
    """

    name: str
    parameter_placeholder: str
    read_only_enforcement: ReadOnlyEnforcement

    def connect(self, connection_config: ConnectionConfig) -> Any:
        """Open a DBAPI connection to the user database described by *config*.

        Implementations import their driver inside this method, never at
        module import time, so that installing DQT does not require every
        supported database's driver.

        Args:
            connection_config: Validated DQT connection configuration. Its
                ``read_only`` flag (default ``True``) selects the read-only
                connection form where the dialect has one.

        Returns:
            An open DBAPI 2.0 connection. The caller owns it and must close
            it.

        Raises:
            ImportError: If the dialect's driver is not installed.
            ValueError: If the DSN is malformed for this dialect.

        Example:
            from dqt.common.models import ConnectionConfig

            config = ConnectionConfig(id="dev", dsn="sqlite:///dev.db")
            connection = dialect.connect(config)
            connection.close()
        """
        ...

    def probe_read_only(self, connection: Any) -> ReadOnlyProbeResult | None:
        """Ask the server whether this open connection can actually write.

        Only meaningful for a dialect whose :attr:`read_only_enforcement` is
        ``ADVISORY``: a ``DRIVER_ENFORCED`` dialect has nothing to ask, and
        returns ``None``. The probe is a metadata query, not an attempted
        write — it must never mutate, and its scope is whatever the dialect
        states in its own finding text.

        Args:
            connection: An open DBAPI connection to the user database.

        Returns:
            A :class:`ReadOnlyProbeResult`, or ``None`` when the dialect
            enforces read-only at the driver and no probe applies.

        Raises:
            Exception: Whatever the driver raises for a failed metadata
                query. Callers that must not fail
                (:func:`dqt.sql._connect.get_connection`) catch it and fall
                back to the plain advisory warning.

        Example:
            result = dialect.probe_read_only(connection)
        """
        ...

    def quote_identifier(self, name: str) -> str:
        """Quote and escape one SQL identifier for this dialect.

        Args:
            name: Raw identifier (schema, table, or column name), exactly as
                it appears in the database catalogue.

        Returns:
            The identifier wrapped in this dialect's delimiters, with any
            embedded delimiter escaped so the identifier cannot terminate
            early.

        Example:
            assert dialect.quote_identifier("orders").endswith("orders" + dialect_close)
        """
        ...

    def qualified_identifier(self, schema_name: str | None, table_name: str) -> str:
        """Return a quoted, possibly schema-qualified table reference.

        Args:
            schema_name: Schema name, or ``None`` for an unqualified
                reference. A dialect may additionally treat its own implicit
                default schema as "unqualified" — SQLite does this for
                ``"main"``.
            table_name: Table name.

        Returns:
            ``schema.table``, both quoted, when a schema qualifier applies;
            otherwise just the quoted table name.

        Example:
            reference = dialect.qualified_identifier(None, "orders")
            assert "orders" in reference
        """
        ...

    #: Expression naming a row's physical address, for tables with no primary
    #: key, or None where the dialect has none stable enough to substitute for
    #: one. SQLite's ``rowid`` is stable for a row's lifetime; PostgreSQL's
    #: ``ctid`` is not -- it moves on UPDATE and under VACUUM FULL -- so
    #: PostgreSQL reports None and cleansing refuses rather than addressing
    #: whatever now sits at a recorded position (`NEW-M`).
    physical_row_locator: str | None

    def fetch_column_metadata(self, connection: Any) -> list[ColumnMetadata]:
        """Read every user column from the database's catalogue.

        System and catalogue schemas are excluded by the implementation;
        views are excluded, so only base tables are reported.

        Args:
            connection: An open connection to this dialect's database,
                normally one returned by :meth:`connect`.

        Returns:
            Column rows ordered by schema, then table, then the table's own
            column order. A table with no columns produces no rows and so
            does not appear at all.

        Example:
            rows = dialect.fetch_column_metadata(connection)
            assert all(row.table_name for row in rows)
        """
        ...

    def fetch_foreign_keys(self, connection: Any) -> list[ForeignKeyMetadata]:
        """Read every user table's foreign-key constraints.

        Returns one entry per constraint, with composite keys already
        regrouped -- see :class:`ForeignKeyMetadata` for why that regrouping
        belongs here rather than in the caller.

        Args:
            connection: An open connection to the profiled database.

        Returns:
            The constraints, in a deterministic order.

        Example:
            keys = dialect.fetch_foreign_keys(connection)
        """
        ...

    def select_aggregates_sql(
        self,
        qualified_table: str,
        expressions: Sequence[str],
        where_clause: str | None = None,
    ) -> str:
        """Build one set-based aggregate query over *qualified_table*.

        This is the seam that keeps profiling and rule evaluation set-based.
        Passing many expressions in one call is what makes a single-pass,
        one-query-per-table profiler possible without changing this
        protocol; passing one is the degenerate case used today.

        Args:
            qualified_table: An already-quoted table reference, as returned
                by :meth:`qualified_identifier`.
            expressions: Aggregate SQL expressions to project, already
                built from quoted identifiers. Must not be empty.
            where_clause: Optional predicate body, without the ``WHERE``
                keyword. Literal values inside it must be bind-parameter
                placeholders, never interpolated text.

        Returns:
            A ``SELECT <expressions> FROM <table>`` statement, with
            ``WHERE <where_clause>`` appended when one is given.

        Raises:
            ValueError: If *expressions* is empty.

        Example:
            sql = dialect.select_aggregates_sql("t", ["COUNT(*)"])
            assert sql.startswith("SELECT COUNT(*) FROM t")
        """
        ...

    def limited_select_sql(
        self,
        qualified_table: str,
        expressions: Sequence[str],
        where_clause: str | None = None,
        limit: int | None = None,
        order_by: Sequence[str] | None = None,
    ) -> str:
        """Build a row-limited ``SELECT``, using this dialect's limit syntax.

        The syntax differs structurally, not just lexically: PostgreSQL and
        SQLite append ``LIMIT n`` after the ``WHERE`` clause, while SQL
        Server puts ``TOP (n)`` between ``SELECT`` and the projection. That
        is why this is a dialect method rather than a shared string suffix.
        DQT needs it wherever evidence must be bounded rather than
        materialised in full.

        Args:
            qualified_table: An already-quoted table reference.
            expressions: SQL expressions to project. Must not be empty.
            where_clause: Optional predicate body, without ``WHERE``.
            limit: Maximum rows to return. ``None`` means no limit, in which
                case the result is identical to
                :meth:`select_aggregates_sql`. Must be positive when given.
            order_by: Already-quoted ordering terms, or None for no
                ordering. A bounded read with no ordering returns an
                arbitrary page, which is fine for issue evidence and
                useless for paging: "any twenty rows" cannot be
                resumed from.

        Returns:
            A ``SELECT`` statement carrying this dialect's row limit.

        Raises:
            ValueError: If *expressions* is empty, or *limit* is not
                positive.

        Example:
            sql = dialect.limited_select_sql("t", ["a"], limit=5)
            assert "5" in sql
        """
        ...

    def delete_duplicates_sql(
        self,
        qualified_table: str,
        ranked_sql: str,
        identity_columns: Sequence[str],
    ) -> str:
        """Delete a ranked duplicate set engine-side, in one statement.

        Deduplicate at scale cannot walk the doomed rows one by one: on a
        server engine that is millions of round-trips, and the rows must not
        travel to the client to be removed at all. This returns the
        dialect's set-based ``DELETE`` for "every row the ranking puts at
        rank > 1", matched on the row identity -- unique per row, so the
        statement is exact by construction and the engine does the walking.

        Args:
            qualified_table: An already-quoted table reference.
            ranked_sql: The ranked ``SELECT`` whose rows carry ``dqt_rank``.
            identity_columns: Already-quoted identity columns.

        Returns:
            The ``DELETE`` statement.

        Example:
            sql = dialect.delete_duplicates_sql("t", ranked, ['"id"'])
            assert sql.startswith("DELETE")
        """
        ...

    def streaming_cursor(self, connection: Any) -> Any:
        """Open a cursor that streams rather than buffers its result.

        A large ``SELECT`` read with an ordinary cursor can mean the whole
        result in client memory before the first page is seen; a streaming
        cursor lets ``fetchmany`` pull pages as the engine produces them.
        PostgreSQL needs a named (server-side) cursor for that; the other
        drivers step lazily already.

        Args:
            connection: An open DBAPI connection.

        Returns:
            A cursor whose ``fetchmany`` is bounded by the page size given,
            never by the size of the result.

        Example:
            cursor = dialect.streaming_cursor(connection)
        """
        ...

    def bounded_distinct_select_sql(
        self,
        qualified_table: str,
        quoted_column: str,
        where_clause: str | None,
        limit: int,
    ) -> str:
        """Build a ``SELECT DISTINCT`` bounded by this dialect's limit syntax.

        Added 2026-12-15 for parity 1.3b (``DATE_GAP``): the walk needs the
        *set* of distinct values, bounded, and the two limit syntaxes cannot
        carry ``DISTINCT`` through :meth:`limited_select_sql`'s expression
        slot — SQL Server requires ``SELECT DISTINCT TOP (n) col``, with
        ``TOP`` *after* ``DISTINCT``, while PostgreSQL and SQLite append
        ``LIMIT n``. One dialect method keeps each engine's composition
        correct where a shared string could not.

        Args:
            qualified_table: An already-quoted table reference.
            quoted_column: The already-quoted column to distinct over.
            where_clause: Optional predicate body, without ``WHERE``.
            limit: Maximum distinct rows to return. Must be positive.

        Returns:
            A ``SELECT DISTINCT`` statement carrying this dialect's row
            limit.

        Raises:
            ValueError: If *limit* is not positive.

        Example:
            sql = dialect.bounded_distinct_select_sql('"t"', '"d"', None, 5)
            assert "DISTINCT" in sql
        """
        ...

    def quarantine_table_ddl(
        self, source_ref: str, dest_ref: str, evidence_columns: Sequence[str]
    ) -> tuple[str, ...]:
        """The statements that create a type-exact quarantine destination.

        Added 2026-12-14 for parity Phase 1.7a. The destination must hold
        every source column with a type that accepts the source's values —
        a guessed length truncates, a guessed precision rounds money — so
        the engine copies the definition itself: ``SELECT INTO`` /
        ``CREATE TABLE AS SELECT ... WHERE 1=0``, then one ``ALTER ADD``
        per evidence column. The evidence values are strings on every
        dialect by decision: an ISO-8601 timestamp sorts, is unambiguous
        across engines, and binds without a driver-specific datetime
        adapter. The column *names* come from the caller (the quarantine
        contract's fixed names); the syntax and types are the dialect's.

        The statements run in order and are returned as a tuple so a caller
        can execute them one per statement where the driver requires it.

        Args:
            source_ref: The already-qualified source table.
            dest_ref: The already-qualified destination table.
            evidence_columns: The evidence column names, in order.

        Returns:
            The copy statement first, then one ALTER per evidence column.

        Example:
            statements = dialect.quarantine_table_ddl('"src"', '"dst"', ["a"])
            assert len(statements) == 2
        """
        ...

    def sampled_table_expression(
        self,
        qualified_table: str,
        strategy: str,
        limit: int,
        seed: int | None,
    ) -> str:
        """Return a table reference that yields at most *limit* rows.

        Substituted where a table name would go, so the caller's aggregates
        run over the sample instead of the table. Aliased, because an
        unaliased subquery is a syntax error on every dialect here.

        Args:
            qualified_table: An already-quoted table reference.
            strategy: ``"random"`` or ``"first_n"``.
            limit: Maximum rows the sample may contain. Must be positive.
            seed: Requested random seed, or None.

        Returns:
            An aliased subquery usable as a table reference.

        Raises:
            ValueError: If *strategy* is unknown, if *limit* is not positive,
                or if a *seed* is given for a random sample. No dialect here
                can seed one inside a single scalar subquery -- PostgreSQL
                needs a separate ``setseed()``, SQLite has no seedable
                ``RANDOM()``, and SQL Server's ``NEWID()`` takes none -- and
                accepting it to produce an unseeded sample is the silent
                failure `1.0.2` had to document.

        Example:
            expression = dialect.sampled_table_expression('"t"', "first_n", 100, None)
        """
        ...

    def regex_not_matching_predicate(
        self,
        quoted_column: str,
        pattern: str,
        connection_config: ConnectionConfig | None = None,
    ) -> str:
        """Build a predicate selecting rows whose value fails *pattern*.

        The returned predicate always excludes ``NULL`` explicitly: a
        ``NULL`` value is "not applicable", not "invalid", and must not be
        counted as a violation.

        *connection_config* is the DSN the predicate will run against. It
        is optional, and the always-native dialects ignore it; a dialect
        whose support depends on what the *server* actually provides
        (SQL Server's ``REGEXP_LIKE``) uses it to probe capability —
        asking the server what it can do rather than what version it is,
        so support follows the server instead of a release number. With
        ``None`` no probe can run: the dialect falls back to its
        unprobed behaviour, which for SQL Server is the named refusal.

        Args:
            quoted_column: An already-quoted column reference.
            pattern: The regular expression source, as written in a rule
                file's ``params.pattern``. It is *validated* here where the
                dialect needs validation up front, but it is never
                interpolated into the returned SQL — the caller binds it as
                a parameter.
            connection_config: The DSN backing this predicate, or None.

        Returns:
            A predicate body, without the ``WHERE`` keyword, containing one
            bind-parameter placeholder for *pattern*.

        Raises:
            ValueError: If this dialect has no regular-expression support at
                all, or if *pattern* is not a valid, length-bounded regular
                expression on a dialect that must compile it in Python.

        Example:
            predicate = dialect.regex_not_matching_predicate('"email"', "^a")
            assert "IS NOT NULL" in predicate
        """
        ...

    def supports_min_max(self, data_type: str) -> bool:
        """Whether ``MIN``/``MAX`` are meaningful over a column of this type.

        Asked per engine rather than answered from a shared table of type
        names, because the same spelling means different things. ``TEXT`` is
        SQLite's ordinary string type and orders fine; on SQL Server ``text``
        is the deprecated LOB type and ``MIN`` over it is an error.

        Args:
            data_type: The column's declared type, as schema discovery
                reported it. Matched case-insensitively.

        Returns:
            ``True`` when the profiler may ask for bounds on this type.

        Example:
            assert dialect.supports_min_max("integer") is True
        """
        ...

    def supports_mean(self, data_type: str) -> bool:
        """Whether ``AVG`` is meaningful over a column of this type.

        Stricter than :meth:`supports_min_max`, and the gate matters more:
        SQLite answers ``AVG`` over a text column with ``0.0`` rather than
        refusing, so an ungated profiler reports the mean of a name column as
        zero. A wrong number is worse than an absent one, because a reader
        cannot tell it from a column that genuinely averages zero.

        Args:
            data_type: The column's declared type, as schema discovery
                reported it. Matched case-insensitively.

        Returns:
            ``True`` only for types the engine can genuinely average.

        Example:
            assert dialect.supports_mean("varchar") is False
        """
        ...

    def supports_distinct(self, data_type: str) -> bool:
        """Whether ``COUNT(DISTINCT ...)`` is meaningful over this type.

        Introduced by `NEW-AF` because ``supports_min_max`` was being asked
        to answer a question it was never designed for: the profiler used to
        emit ``COUNT(DISTINCT col)`` unconditionally, for every column, and
        some types cannot be compared for equality at all. PostgreSQL raises
        on ``json``, ``point`` and its other geometric types; SQL Server
        raises on ``text``, ``ntext``, ``image``, ``xml``, ``geography`` and
        ``geometry``. A single unsupported column then failed the whole
        table's one aggregate query, not just that column's statistic.

        Deliberately a separate question from :meth:`supports_min_max`:
        PostgreSQL's ``jsonb`` and ``bytea`` are comparable (and so support
        this) while remaining unorderable (so ``supports_min_max`` is still
        ``False`` for them) -- one shared "unordered" set could not answer
        both questions correctly at once.

        Args:
            data_type: The column's declared type, as schema discovery
                reported it. Matched case-insensitively.

        Returns:
            ``True`` when the profiler may ask for a distinct count on this
            type. When ``False``, both the raw and the case/space-folded
            distinct counts are skipped for that column, so uniqueness and
            consistency are left unmeasured for it rather than scored as if
            they had been checked.

        Example:
            assert dialect.supports_distinct("integer") is True
        """
        ...

    def supports_date_gap(self, data_type: str) -> bool:
        """Whether the DATE_GAP coverage walk (parity 1.3b) is meaningful here.

        Asked per engine because the answer is per-engine truth. PostgreSQL
        and SQL Server have a true ``date`` type, and v1's settled semantics
        walk date columns only: every other type is refused by name,
        ``timestamp`` included, because day-truncating a timestamp is a
        settled semantics decision, not a v1 guess. SQLite has no true date
        type — its date convention is ISO-8601 text (this repo's own seed
        convention) — so its gate is the FRESHNESS one: orderable types
        qualify, and a value that is not a date fails loudly at verdict
        time instead of being silently skipped.

        Args:
            data_type: The column's declared type, as schema discovery
                reported it. Matched case-insensitively.

        Returns:
            ``True`` when the engine may fetch and walk this type's dates.

        Example:
            assert dialect.supports_date_gap("date") is True
        """
        ...

    def is_text_type(self, data_type: str) -> bool:
        """Whether this type holds text that case and whitespace folding can affect.

        Introduced by `NEW-AF` to replace inferring "text-like" from
        ``supports_min_max(data_type) and not supports_mean(data_type)``.
        That inference caught every orderable, non-numeric type -- on
        PostgreSQL that includes ``date``, ``timestamp``, ``time``,
        ``interval``, ``boolean`` and ``uuid`` -- and asked for
        ``COUNT(DISTINCT LOWER(TRIM(col)))`` over them. PostgreSQL has no
        implicit cast from any of those types to ``text``, so the query
        failed outright rather than merely wasting an aggregate. Only a
        column that actually stores character data should be asked this
        question at all.

        Args:
            data_type: The column's declared type, as schema discovery
                reported it. Matched case-insensitively.

        Returns:
            ``True`` only for types that genuinely store text.

        Example:
            assert dialect.is_text_type("varchar") is True
        """
        ...

    def mean_expression(self, quoted_column: str, data_type: str) -> str:
        """Return the complete ``AVG`` expression for a mean-supporting column.

        Only called where :meth:`supports_mean` is already ``True``; this
        method decides *how* to average, not *whether* to. Introduced by
        `NEW-AF` because bare ``AVG(col)`` is wrong on two engines in ways
        that never raise: SQL Server's ``AVG`` over an integer column
        truncates towards the integer (``AVG(1, 2)`` is ``1``, not ``1.5``)
        and can overflow the accumulator entirely once the sum passes the
        ``int`` range, and PostgreSQL has no ``AVG(money)`` at all.

        Args:
            quoted_column: An already-quoted column reference.
            data_type: The column's declared type, as schema discovery
                reported it. Matched case-insensitively.

        Returns:
            A complete ``AVG(...)`` SQL expression for this column.

        Example:
            expression = dialect.mean_expression('"score"', "integer")
            assert expression.startswith("AVG(")
        """
        ...

    def normalized_text_expression(self, quoted_column: str) -> str:
        """Return an expression folding case and surrounding whitespace.

        Used to ask whether the same value is written more than one way --
        ``"Tehran"``, ``"tehran"`` and ``" Tehran "`` are one city recorded
        three ways. Comparing the distinct count of this against the distinct
        count of the raw column finds that in a single pass.

        Asked of the dialect rather than assumed because ``TRIM`` arrived in
        SQL Server only in 2017, and an engine needing
        ``LTRIM(RTRIM(...))`` should be able to say so without the caller
        knowing.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            An SQL expression yielding the folded value.

        Example:
            expression = dialect.normalized_text_expression('"city"')
        """
        ...

    def char_length_sql(self, column_sql: str) -> str:
        """Return the expression yielding the value's character count.

        Added for parity DQT-03 (``STRING_LENGTH``): the count must mean
        *characters*, and the engines disagree about trailing spaces.
        SQLite's ``LENGTH`` and PostgreSQL's ``CHAR_LENGTH`` count every
        character, while T-SQL's ``LEN`` strips trailing spaces --
        ``LEN('abc ')`` is 3 where the honest answer is 4. A dialect whose
        engine deviates compensates here, so the rule engine never branches
        on the engine name and never gets a length that silently ignores
        trailing whitespace.

        Args:
            column_sql: An already-quoted column reference (or any SQL text
                expression).

        Returns:
            An SQL expression yielding the character count. NULL in, NULL
            out -- the callers guard with ``IS NOT NULL`` before asking.

        Example:
            assert SqliteDialect().char_length_sql('"c"') == 'LENGTH("c")'
        """
        ...

    def stddev_sql(self, quoted_column: str) -> str | None:
        """Return the standard-deviation aggregate for a numeric column, or None.

        Added for parity DQT-11 (rich profiling). Only called where
        :meth:`supports_mean` is already ``True``; this decides *how* to
        measure a column's spread, not *whether*. The engines disagree on
        which spread they offer, and each implementation says so plainly:
        PostgreSQL and SQL Server give a **sample** standard deviation,
        while SQLite has no built-in one and answers ``None`` rather than
        pass off a differently-defined deviation as the same number. The
        caller records the absence honestly
        (:attr:`dqt.sql.profiling.ColumnProfile.stddev_value`).

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            A complete standard-deviation aggregate expression, or ``None``
            when this engine offers no genuine one.

        Example:
            assert PostgresqlDialect().stddev_sql('"x"') == 'STDDEV_SAMP("x")'
        """
        ...

    def numeric_value_sql(self, quoted_column: str, data_type: str) -> str:
        """Return an expression yielding the column's value as a number.

        Most numeric types are already comparable and aggregatable as-is, so
        the default returns the column unchanged. A dialect whose engine has
        a numeric-flavoured type that does NOT take the ordinary numeric
        operators or aggregates overrides this to cast it -- PostgreSQL's
        ``money``, for one, has no ``STDDEV_SAMP`` and no ``= 0`` operator and
        must be read ``CAST(... AS NUMERIC)`` first (parity DQT-11). The
        caller (the profiler's numeric counters) asks this so a money column
        is counted and spread like any other numeric, never silently skipped
        or wrongly rejected.

        Args:
            quoted_column: An already-quoted column reference.
            data_type: The column's declared type.

        Returns:
            An SQL expression yielding the column as a numeric value.

        Example:
            assert SqliteDialect().numeric_value_sql('"x"', "integer") == '"x"'
        """
        ...

    def exact_text_expression(self, quoted_column: str) -> str:
        """Return an expression whose distinct count is case- and space-sensitive.

        Introduced by `NEW-AF`. A column's raw ``COUNT(DISTINCT col)`` runs
        under that column's own collation, and a case-insensitive one --
        SQL Server's default ``*_CI_AS`` collations, or a SQLite column
        declared ``COLLATE NOCASE`` -- already treats ``'Tehran'`` and
        ``'tehran'`` as one value. The raw distinct count then equals the
        folded one, and consistency silently reports a perfect ``1.0``
        exactly where two spellings of the same value should have been
        flagged. This expression forces a byte-exact comparison regardless
        of the column's own collation, so the raw distinct count means the
        same thing on every column of every dialect.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            An SQL expression whose ``COUNT(DISTINCT ...)`` is sensitive to
            case and trailing whitespace whatever the column's collation.

        Example:
            expression = dialect.exact_text_expression('"city"')
        """
        ...

    def approximate_distinct_expression(self, quoted_column: str) -> str | None:
        """Return an approximate distinct-count expression, if one exists.

        ``COUNT(DISTINCT ...)`` is expensive at scale, and some databases
        offer a sketch-based approximation instead. This method reports
        whether that is available so a caller can offer it as an option
        rather than assuming it exists everywhere.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            An SQL expression approximating the distinct count of the
            column, or ``None`` when this dialect has no built-in
            approximation and the caller must fall back to an exact
            ``COUNT(DISTINCT ...)``.

        Example:
            expression = dialect.approximate_distinct_expression('"customer_id"')
            assert expression is None or "customer_id" in expression
        """
        ...


def normalized_type_name(data_type: str) -> str:
    """Reduce a declared type to a bare, comparable name.

    ``VARCHAR(50)`` and ``numeric(10, 2)`` name the same types as ``varchar``
    and ``numeric``; the parameters say how big, not what kind.

    Matching is by **whole normalized name**, never by substring, and that is
    a correctness requirement rather than a style choice. PostgreSQL's
    ``point`` and ``interval`` both contain the letters ``int``, so a
    substring test for numeric types classifies a geometric point as a
    number and asks the database for its mean.

    Args:
        data_type: The declared type, as schema discovery reported it.

    Returns:
        Lowercased, with any parameter list and surrounding space removed.

    Example:
        assert normalized_type_name("VARCHAR(50)") == "varchar"
    """
    return data_type.split("(", 1)[0].strip().lower()


def _group_foreign_key_rows(rows: Sequence[Any]) -> list[ForeignKeyMetadata]:
    """Regroup per-column catalogue rows into whole constraints.

    PostgreSQL and SQL Server both report a composite key as one row per
    column, and both need the same regrouping, so it lives here rather than
    twice. Rows must arrive ordered by constraint and then by the column's
    position within it -- that ordering is what keeps a child column aligned
    with the parent column it references.

    Args:
        rows: ``(constraint_name, schema, table, column, referenced_schema,
            referenced_table, referenced_column)`` tuples.

    Returns:
        One :class:`ForeignKeyMetadata` per constraint.

    Example:
        keys = _group_foreign_key_rows(cursor.fetchall())
    """
    grouped: dict[tuple[str, str, str], list[Any]] = {}
    for row in rows:
        grouped.setdefault((str(row[0]), str(row[1]), str(row[2])), []).append(row)

    return [
        ForeignKeyMetadata(
            schema_name=key[1],
            table_name=key[2],
            columns=tuple(str(r[3]) for r in members),
            referenced_schema=str(members[0][4]),
            referenced_table=str(members[0][5]),
            referenced_columns=tuple(str(r[6]) for r in members),
            constraint_name=key[0],
        )
        for key, members in grouped.items()
    ]


def quote_with_doubled_delimiter(name: str, quote_char: str) -> str:
    """Quote *name* with a symmetric delimiter, doubling embedded occurrences.

    This is the ANSI identifier-quoting algorithm, shared by every dialect
    whose opening and closing delimiter are the same character. SQL Server's
    bracket form is asymmetric and does not use this function — which is
    exactly why the algorithm lives here as a shared helper rather than as a
    single hard-coded rule.

    Args:
        name: Raw identifier.
        quote_char: The delimiter character, e.g. ``'"'``.

    Returns:
        The quoted identifier, with every embedded *quote_char* doubled.

    Example:
        assert quote_with_doubled_delimiter("orders", '"') == '"orders"'
        assert quote_with_doubled_delimiter('a"b', '"') == '"a""b"'
    """
    escaped = name.replace(quote_char, quote_char * 2)
    return f"{quote_char}{escaped}{quote_char}"


def ansi_select_aggregates_sql(
    qualified_table: str,
    expressions: Sequence[str],
    where_clause: str | None = None,
) -> str:
    """Build a ``SELECT ... FROM ... [WHERE ...]`` statement in ANSI form.

    Every dialect DQT supports shares this shape, so it is implemented once
    here and delegated to, rather than written out in each dialect module.

    Args:
        qualified_table: An already-quoted table reference.
        expressions: SQL expressions to project. Must not be empty.
        where_clause: Optional predicate body, without the ``WHERE`` keyword.

    Returns:
        The assembled statement, with expressions comma-separated.

    Raises:
        ValueError: If *expressions* is empty — a ``SELECT`` with no
            projection is a programming error, not a query.

    Example:
        sql = ansi_select_aggregates_sql("t", ["COUNT(*)"], '"c" IS NULL')
        assert sql == 'SELECT COUNT(*) FROM t WHERE "c" IS NULL'
    """
    if not expressions:
        raise ValueError("A SELECT needs at least one expression to project.")
    statement = f"SELECT {', '.join(expressions)} FROM {qualified_table}"
    if where_clause:
        statement = f"{statement} WHERE {where_clause}"
    return statement


def validate_row_limit(limit: int | None) -> None:
    """Reject a non-positive row limit before it reaches any SQL text.

    Args:
        limit: The candidate limit, or ``None`` for "no limit".

    Returns:
        ``None``. This function exists for its exception.

    Raises:
        ValueError: If *limit* is given and is not strictly positive. A
            zero or negative limit is always a caller mistake, and letting
            it through would produce SQL whose meaning differs per database.

    Example:
        validate_row_limit(10)
        validate_row_limit(None)
    """
    if limit is not None and limit <= 0:
        raise ValueError(f"Row limit must be a positive integer, got {limit!r}.")
