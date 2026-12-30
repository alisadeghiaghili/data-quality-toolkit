"""
dqt.sql.dialects.postgresql
===========================

The PostgreSQL dialect: ANSI identifier quoting, a read-only session, the
``information_schema.columns`` introspection query, and the native ``~``
regular-expression operator.

Driver. This module uses ``psycopg`` (v3) and nothing else. Before `DQT-08`
the codebase opened PostgreSQL connections with ``psycopg`` in one module and
``psycopg2`` in another — two drivers, two read-only mechanisms, one
codebase. ``psycopg`` v3 is the maintained line and has a first-class
read-only property, so it is the survivor; ``psycopg2-binary`` is gone from
the ``postgres`` extra.

Untested against a real server. There is no PostgreSQL instance in this
repository's CI and no PostgreSQL driver installed in its development
environment, so everything below that requires a live connection is
unexercised. The pure SQL-construction methods are unit-tested; the
connection and introspection paths are not.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from dqt.common.models import ConnectionConfig
from dqt.sql.dialects.base import (
    ColumnMetadata,
    ForeignKeyMetadata,
    ReadOnlyEnforcement,
    ReadOnlyProbeResult,
    _group_foreign_key_rows,
    ansi_select_aggregates_sql,
    normalized_type_name,
    quote_with_doubled_delimiter,
    validate_row_limit,
)

#: Foreign keys with their columns, ordered so a composite key's child and
#: parent columns line up by position.
FOREIGN_KEY_METADATA_SQL = """
    SELECT
        tc.constraint_name,
        tc.table_schema,
        tc.table_name,
        kcu.column_name,
        ccu.table_schema  AS referenced_schema,
        ccu.table_name    AS referenced_table,
        ccu.column_name   AS referenced_column
    FROM information_schema.table_constraints AS tc
    JOIN information_schema.key_column_usage AS kcu
      ON tc.constraint_name = kcu.constraint_name
     AND tc.table_schema = kcu.table_schema
    JOIN information_schema.constraint_column_usage AS ccu
      ON ccu.constraint_name = tc.constraint_name
     AND ccu.constraint_schema = tc.constraint_schema
    WHERE tc.constraint_type = 'FOREIGN KEY'
      AND tc.table_schema NOT IN ('pg_catalog', 'information_schema')
    ORDER BY tc.constraint_name, kcu.ordinal_position
"""

# One query returns every user column, already ordered, so discovery costs a
# single round trip regardless of how many tables the database holds.
# The primary-key columns are LEFT JOINed rather than fetched by a subquery so
# that a table without a primary key still returns its columns instead of
# vanishing from discovery. Cleansing needs to know a table has no key
# (NEW-M); it cannot learn that from a table it never sees.
COLUMN_METADATA_SQL = """
                SELECT
                    c.table_schema,
                    c.table_name,
                    c.column_name,
                    c.data_type,
                    c.is_nullable,
                    (k.column_name IS NOT NULL) AS is_primary_key
                FROM information_schema.columns AS c
                LEFT JOIN information_schema.table_constraints AS tc
                    ON tc.table_schema = c.table_schema
                    AND tc.table_name = c.table_name
                    AND tc.constraint_type = 'PRIMARY KEY'
                LEFT JOIN information_schema.key_column_usage AS k
                    ON k.constraint_name = tc.constraint_name
                    AND k.table_schema = c.table_schema
                    AND k.table_name = c.table_name
                    AND k.column_name = c.column_name
                WHERE c.table_schema NOT IN ('information_schema', 'pg_catalog')
                ORDER BY c.table_schema, c.table_name, c.ordinal_position
                """


#: Types this dialect can average. Serial types are included because they are integers with a
#: default attached, and a DBA profiling one wants its range.
_NUMERIC_TYPES: frozenset[str] = frozenset(
    {
        "smallint",
        "integer",
        "int",
        "int2",
        "int4",
        "int8",
        "bigint",
        "decimal",
        "numeric",
        "real",
        "double precision",
        "float",
        "float4",
        "float8",
        "smallserial",
        "serial",
        "bigserial",
        "money",
    }
)

#: Types this dialect cannot order. The geometric types are the reason matching is by whole name:
#: ``point`` and ``interval`` both contain the letters ``int``. ``blob`` is
#: not a PostgreSQL type and is listed defensively -- if discovery ever
#: reports one, refusing to order it is the safe answer. ``boolean``/``bool``
#: and ``uuid`` are here (`NEW-AF`) because PostgreSQL has no ``min``/``max``
#: for either -- ``ERROR: function min(boolean) does not exist``.
_UNORDERED_TYPES: frozenset[str] = frozenset(
    {
        "bytea",
        "json",
        "jsonb",
        "xml",
        "point",
        "line",
        "lseg",
        "box",
        "path",
        "polygon",
        "circle",
        "blob",
        "boolean",
        "bool",
        "uuid",
    }
)

#: Types this dialect cannot compare for equality at all, so ``COUNT(DISTINCT
#: ...)`` over them fails outright (`NEW-AF`). Deliberately a *different* set
#: from ``_UNORDERED_TYPES``: ``jsonb`` and ``bytea`` are comparable, so they
#: support a distinct count even though neither orders under ``MIN``/``MAX``.
_NO_DISTINCT_TYPES: frozenset[str] = frozenset(
    {
        "json",
        "xml",
        "point",
        "line",
        "lseg",
        "box",
        "path",
        "polygon",
        "circle",
    }
)

#: Types this dialect stores as character data (`NEW-AF`). Matched by whole
#: name, unlike SQLite's substring affinity rule: PostgreSQL's
#: ``information_schema.columns.data_type`` reports one of these exact
#: spellings for a character column, never a superstring of one.
_TEXT_TYPES: frozenset[str] = frozenset(
    {
        "text",
        "character varying",
        "varchar",
        "character",
        "char",
        "bpchar",
        "citext",
        "name",
    }
)


class PostgresqlDialect:
    """PostgreSQL's implementation of the ``Dialect`` protocol.

    PostgreSQL is DQT's primary production target. It has real schemas, a
    server-side read-only session mode, and a native regular-expression
    operator, so it needs none of SQLite's compensations.

    Attributes:
        name: Always ``"postgresql"``. The ``postgres://`` DSN alias resolves
            to this same name, so downstream code sees one spelling.
        parameter_placeholder: Always ``"%s"`` — ``psycopg`` uses the
            ``pyformat`` paramstyle.
        read_only_enforcement: ``DRIVER_ENFORCED``. A read-only session
            makes the server reject writes.

    Example:
        dialect = PostgresqlDialect()
        assert dialect.quote_identifier("orders") == '"orders"'
    """

    name = "postgresql"
    #: ctid is a physical address: it moves when a row is updated and under
    #: VACUUM FULL. A stored plan holding ctids could address different rows
    #: when applied, so cleansing requires a primary key here instead.
    physical_row_locator: str | None = None

    parameter_placeholder = "%s"
    read_only_enforcement = ReadOnlyEnforcement.DRIVER_ENFORCED

    def connect(self, connection_config: ConnectionConfig) -> Any:
        """Open a ``psycopg`` (v3) connection, read-only unless opted out.

        When ``connection_config.read_only`` is ``True`` (the default) the
        connection's ``read_only`` property is set before any transaction
        begins, which makes every subsequent transaction on it read-only at
        the server rather than by convention.

        Behaviour note for reviewers. Before `DQT-08` the rule engine reached
        PostgreSQL through ``psycopg2`` and issued ``SET SESSION
        CHARACTERISTICS AS TRANSACTION READ ONLY``. This is the ``psycopg``
        v3 equivalent, not a translation of that statement. Both make the
        session read-only. Both are exercised: CI runs the four-hash read-only
        proof against a live PostgreSQL 16 container — the ``test-postgres``
        job in ``.github/workflows/ci.yaml``, via
        ``tests/integration/test_read_only_proof.py`` — and that job fails if
        its suite skips.

        Args:
            connection_config: Validated connection configuration whose DSN
                starts with ``postgresql://`` or ``postgres://``. The DSN is
                passed through to the driver unmodified.

        Returns:
            An open ``psycopg.Connection``.

        Raises:
            ImportError: If ``psycopg`` is not installed. DQT reports the
                missing optional dependency rather than degrading to a
                different driver or a wrong answer.

        Example:
            from dqt.common.models import ConnectionConfig

            config = ConnectionConfig(id="prod", dsn="postgresql://u:p@host/db")
            connection = PostgresqlDialect().connect(config)  # requires psycopg
            connection.close()
        """
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "PostgreSQL support requires the 'psycopg' package. "
                "Install it with: pip install 'dqt[postgres]'"
            ) from exc
        connection = psycopg.connect(connection_config.dsn)
        if connection_config.read_only:
            # psycopg v3: setting this outside a transaction makes every
            # subsequent transaction on the session read-only at the server.
            connection.read_only = True
        return connection

    def quote_identifier(self, name: str) -> str:
        """Quote one identifier using ANSI double quotes.

        Args:
            name: Raw identifier (schema, table, or column name).

        Returns:
            The identifier in double quotes, with embedded double quotes
            doubled.

        Example:
            assert PostgresqlDialect().quote_identifier('a"b') == '"a""b"'
        """
        return quote_with_doubled_delimiter(name, '"')

    def qualified_identifier(self, schema_name: str | None, table_name: str) -> str:
        """Return a quoted, schema-qualified table reference.

        Unlike SQLite, PostgreSQL has no implicit schema name to suppress:
        every schema name it reports, ``main`` included, is a real schema a
        DBA created, and dropping it would silently retarget the query at
        whatever the ``search_path`` resolves to.

        Args:
            schema_name: Schema name, or ``None`` to leave the reference
                unqualified and let ``search_path`` resolve it.
            table_name: Table name.

        Returns:
            ``"schema"."table"`` whenever *schema_name* is given, otherwise
            just ``"table"``.

        Example:
            reference = PostgresqlDialect().qualified_identifier("public", "orders")
            assert reference == '"public"."orders"'
        """
        if schema_name:
            return f"{self.quote_identifier(schema_name)}.{self.quote_identifier(table_name)}"
        return self.quote_identifier(table_name)

    def fetch_column_metadata(self, connection: Any) -> list[ColumnMetadata]:
        """Read every user column from ``information_schema.columns``.

        Costs exactly one round trip regardless of table count.

        Args:
            connection: An open ``psycopg`` connection.

        Returns:
            Column rows ordered by schema, table, and ordinal position, with
            the catalogue schemas ``information_schema`` and ``pg_catalog``
            excluded.

        Example:
            rows = PostgresqlDialect().fetch_column_metadata(connection)
            assert all(row.schema_name != "pg_catalog" for row in rows)
        """
        with connection.cursor() as cursor:
            cursor.execute(COLUMN_METADATA_SQL)
            rows = cursor.fetchall()
        return [
            ColumnMetadata(
                schema_name=schema_name,
                table_name=table_name,
                column_name=column_name,
                data_type=data_type,
                nullable=(is_nullable == "YES"),
                is_primary_key=bool(is_primary_key),
            )
            for (
                schema_name,
                table_name,
                column_name,
                data_type,
                is_nullable,
                is_primary_key,
            ) in rows
        ]

    def fetch_foreign_keys(self, connection: Any) -> list[ForeignKeyMetadata]:
        """Read foreign keys from ``information_schema``.

        One query. The ``ordinal_position`` ordering is what keeps a
        composite key's columns aligned with the parent's, and the ordering
        by constraint name keeps the output deterministic.

        Args:
            connection: An open PostgreSQL connection.

        Returns:
            The constraints, with composite keys regrouped.

        Example:
            keys = PostgresqlDialect().fetch_foreign_keys(connection)
        """
        cursor = connection.cursor()
        cursor.execute(FOREIGN_KEY_METADATA_SQL)
        return _group_foreign_key_rows(cursor.fetchall())

    def select_aggregates_sql(
        self,
        qualified_table: str,
        expressions: Sequence[str],
        where_clause: str | None = None,
    ) -> str:
        """Build a set-based aggregate query in ANSI form.

        Args:
            qualified_table: An already-quoted table reference.
            expressions: Aggregate expressions to project. Must not be empty.
            where_clause: Optional predicate body, without ``WHERE``.

        Returns:
            The assembled ``SELECT`` statement.

        Raises:
            ValueError: If *expressions* is empty.

        Example:
            sql = PostgresqlDialect().select_aggregates_sql('"t"', ["COUNT(*)"])
            assert sql == 'SELECT COUNT(*) FROM "t"'
        """
        return ansi_select_aggregates_sql(qualified_table, expressions, where_clause)

    def limited_select_sql(
        self,
        qualified_table: str,
        expressions: Sequence[str],
        where_clause: str | None = None,
        limit: int | None = None,
        order_by: Sequence[str] | None = None,
    ) -> str:
        """Build a ``SELECT`` bounded by PostgreSQL's trailing ``LIMIT`` clause.

        Args:
            qualified_table: An already-quoted table reference.
            expressions: Expressions to project. Must not be empty.
            where_clause: Optional predicate body, without ``WHERE``.
            limit: Maximum rows, or ``None`` for no limit.
            order_by: Already-quoted ordering terms, or None for no
                ordering. A bounded read with no ordering returns an
                arbitrary page, which is fine for issue evidence and
                useless for paging: "any twenty rows" cannot be
                resumed from.

        Returns:
            The assembled statement with ``LIMIT <n>`` appended when *limit*
            is given.

        Raises:
            ValueError: If *expressions* is empty, or *limit* is not positive.

        Example:
            sql = PostgresqlDialect().limited_select_sql('"t"', ["*"], limit=5)
            assert sql == 'SELECT * FROM "t" LIMIT 5'
        """
        validate_row_limit(limit)
        statement = ansi_select_aggregates_sql(qualified_table, expressions, where_clause)
        if order_by:
            statement = f"{statement} ORDER BY {', '.join(order_by)}"
        if limit is None:
            return statement
        return f"{statement} LIMIT {limit}"

    def delete_duplicates_sql(
        self,
        qualified_table: str,
        ranked_sql: str,
        identity_columns: Sequence[str],
    ) -> str:
        """Set-based dedup DELETE for PostgreSQL, matched on the row identity.

        Row-value ``IN`` over the unique identity is the portable exact form:
        one statement, the engine walks the set, nothing travels.

        Args:
            qualified_table: An already-quoted table reference.
            ranked_sql: The ranked SELECT carrying ``dqt_rank``.
            identity_columns: Already-quoted identity columns.

        Returns:
            The DELETE statement.

        Example:
            sql = PostgresqlDialect().delete_duplicates_sql("t", "SELECT 1", ['"id"'])
            assert "IN" in sql
        """
        keys = ", ".join(identity_columns)
        return (
            f"DELETE FROM {qualified_table} WHERE ({keys}) IN "
            f"(SELECT {keys} FROM ({ranked_sql}) WHERE dqt_rank > 1)"
        )

    def streaming_cursor(self, connection: Any) -> Any:
        """A named (server-side) cursor.

        PostgreSQL buffers an ordinary cursor's whole result client-side,
        which is exactly the memory a million-row stream must not pay; a
        named cursor lets the server hold the result and ship pages.

        Args:
            connection: An open DBAPI connection.

        Returns:
            A server-side cursor whose ``fetchmany`` ships pages.

        Example:
            cursor = PostgresqlDialect().streaming_cursor(connection)
        """
        return connection.cursor(name="dqt_dedup_stream")

    def bounded_distinct_select_sql(
        self,
        qualified_table: str,
        quoted_column: str,
        where_clause: str | None,
        limit: int,
    ) -> str:
        """Build a ``SELECT DISTINCT`` bounded by PostgreSQL's trailing ``LIMIT``.

        ``DISTINCT`` rides in the expression slot here because PostgreSQL's
        limit is a suffix: ``SELECT DISTINCT "d" FROM "t" LIMIT 5`` is
        valid, and the limit applies to the distinct rows. SQL Server
        composes the same statement differently — see its own method.

        Args:
            qualified_table: An already-quoted table reference.
            quoted_column: The already-quoted column to distinct over.
            where_clause: Optional predicate body, without ``WHERE``.
            limit: Maximum distinct rows to return.

        Returns:
            The assembled statement with ``LIMIT <n>`` appended.

        Raises:
            ValueError: If *limit* is not positive.

        Example:
            sql = PostgresqlDialect().bounded_distinct_select_sql('"t"', '"d"', None, 5)
            assert sql == 'SELECT DISTINCT "d" FROM "t" LIMIT 5'
        """
        return self.limited_select_sql(
            qualified_table, [f"DISTINCT {quoted_column}"], where_clause, limit
        )

    def supports_date_gap(self, data_type: str) -> bool:
        """Whether the coverage walk can fetch and walk this type's dates.

        PostgreSQL has a true ``date`` type, and v1's settled semantics
        walk date columns only: every other type is refused by name,
        ``timestamp`` included — day-truncating a timestamp is a settled
        semantics decision (which day boundary, which timezone frame),
        not a v1 guess.

        Args:
            data_type: The column's declared type.

        Returns:
            ``True`` only for the ``date`` type.

        Example:
            assert PostgresqlDialect().supports_date_gap("date") is True
            assert PostgresqlDialect().supports_date_gap("timestamp") is False
        """
        return normalized_type_name(data_type) == "date"

    def quarantine_table_ddl(
        self, source_ref: str, dest_ref: str, evidence_columns: Sequence[str]
    ) -> tuple[str, ...]:
        """Create the destination as a type-exact copy, then add evidence.

        PostgreSQL's ``CREATE TABLE AS SELECT`` copies every column's type
        with its modifiers (a ``varchar(200)`` stays one) but not its
        constraints — which is what a destination wants: no primary key of
        its own. ``ALTER TABLE ADD COLUMN`` is PostgreSQL's syntax, and the
        evidence columns are TEXT: an ISO-8601 string timestamp sorts, is
        unambiguous across engines, and binds through every driver without
        a driver-specific datetime adapter — the log's ``applied_at`` stays
        the authoritative moment.

        Args:
            source_ref: The already-qualified source table.
            dest_ref: The already-qualified destination table.
            evidence_columns: The evidence column names, in order.

        Returns:
            The CTAS statement, then one ALTER per evidence column.

        Example:
            statements = PostgresqlDialect().quarantine_table_ddl(
                '"s"', '"d"', ["a"]
            )
            assert statements[0].startswith("CREATE TABLE")
        """
        return (
            f"CREATE TABLE {dest_ref} AS SELECT * FROM {source_ref} WHERE 1=0",
            *(
                f"ALTER TABLE {dest_ref} ADD COLUMN {self.quote_identifier(name)} TEXT"
                for name in evidence_columns
            ),
        )

    def sampled_table_expression(
        self,
        qualified_table: str,
        strategy: str,
        limit: int,
        seed: int | None,
    ) -> str:
        """Return a table reference yielding at most *limit* rows.

        Args:
            qualified_table: An already-quoted table reference.
            strategy: ``"random"`` or ``"first_n"``.
            limit: Maximum rows. Must be positive.
            seed: Requested random seed, or None.

        Returns:
            An aliased subquery usable as a table reference.

        Raises:
            ValueError: If the strategy is unknown, the limit is not
                positive, or a seed is given for a random sample.

        Example:
            expression = dialect.sampled_table_expression('"t"', "first_n", 10, None)
        """
        if limit <= 0:
            raise ValueError(f"A sample needs a positive limit; got {limit}.")
        if strategy not in ("random", "first_n"):
            raise ValueError(f"Unknown sampling strategy {strategy!r}. Use 'random' or 'first_n'.")
        if seed is not None and strategy == "random":
            raise ValueError(
                "A random sample cannot take a seed on this dialect. PostgreSQL "
                "needs a separate setseed() call, SQLite has no seedable "
                "RANDOM(), and SQL Server's NEWID() takes none -- so honouring "
                "the seed is impossible here and ignoring it would produce an "
                "unseeded sample while the config said otherwise. Remove the "
                "seed, or use strategy='first_n', which is already reproducible."
            )
        order = " ORDER BY RANDOM()" if strategy == "random" else ""
        return f"(SELECT * FROM {qualified_table}{order} LIMIT {limit}) AS dqt_sample"

    def regex_not_matching_predicate(
        self,
        quoted_column: str,
        pattern: str,
        connection_config: ConnectionConfig | None = None,
    ) -> str:
        """Build a "value does not match" predicate using the native ``~`` operator.

        PostgreSQL evaluates ``~`` inside the server, so no pattern is
        compiled in Python and no row is round-tripped through a callback.
        This is the reason the rule engine asks the dialect for this
        predicate instead of assuming SQLite's ``REGEXP`` everywhere.

        Args:
            quoted_column: An already-quoted column reference.
            pattern: Regular expression source. Not validated here — the
                server is the authority on POSIX regex syntax, and
                pre-validating with Python's :mod:`re` would reject patterns
                PostgreSQL accepts. Bound as a parameter by the caller.
            connection_config: Unused — PostgreSQL always matches natively.
                The parameter exists so the engine passes the DSN through
                without branching on dialect name.

        Returns:
            ``<col> IS NOT NULL AND NOT (<col> ~ %s)`` — one ``pyformat``
            placeholder for the pattern.

        Example:
            predicate = PostgresqlDialect().regex_not_matching_predicate('"e"', "^a")
            assert predicate == '"e" IS NOT NULL AND NOT ("e" ~ %s)'
        """
        return (
            f"{quoted_column} IS NOT NULL AND NOT ({quoted_column} ~ {self.parameter_placeholder})"
        )

    def probe_read_only(self, connection: Any) -> ReadOnlyProbeResult | None:
        """Nothing to ask: PostgreSQL enforces read-only at the session.

        The read-only transaction set at connect makes every write fail at
        the server for this connection, so there is no privilege state for a
        probe to discover. Returns ``None``; the probe protocol exists for
        the ``ADVISORY`` dialects.

        Args:
            connection: An open DBAPI connection (unused).

        Returns:
            Always ``None``.

        Example:
            assert PostgresqlDialect().probe_read_only(connection) is None
        """
        return None

    def supports_min_max(self, data_type: str) -> bool:
        """Whether ``MIN``/``MAX`` are meaningful over this type.

        Args:
            data_type: The column's declared type.

        Returns:
            ``True`` unless the type is one this engine cannot order.

        Example:
            assert dialect.supports_min_max("integer") is True
        """
        return normalized_type_name(data_type) not in _UNORDERED_TYPES

    def supports_mean(self, data_type: str) -> bool:
        """Whether ``AVG`` is meaningful over this type.

        Args:
            data_type: The column's declared type.

        Returns:
            ``True`` only for genuinely averageable types.

        Example:
            assert dialect.supports_mean("varchar") is False
        """
        return normalized_type_name(data_type) in _NUMERIC_TYPES

    def supports_distinct(self, data_type: str) -> bool:
        """Whether this type can be compared for equality at all.

        Args:
            data_type: The column's declared type.

        Returns:
            ``False`` for PostgreSQL's ``json`` and its geometric types,
            which have no equality operator and so cannot appear inside
            ``COUNT(DISTINCT ...)``. ``True`` otherwise, including for
            ``jsonb`` and ``bytea``, which are comparable even though they do
            not order.

        Example:
            assert PostgresqlDialect().supports_distinct("json") is False
            assert PostgresqlDialect().supports_distinct("jsonb") is True
        """
        return normalized_type_name(data_type) not in _NO_DISTINCT_TYPES

    def is_text_type(self, data_type: str) -> bool:
        """Whether this type is one of PostgreSQL's character types.

        Args:
            data_type: The column's declared type.

        Returns:
            ``True`` for ``text``, the ``varchar``/``character varying``
            family, ``bpchar``, ``citext`` and ``name``. ``False`` for
            ``date``, ``timestamp``, ``boolean``, ``uuid`` and every other
            orderable-but-not-numeric type -- none of those store character
            data, and PostgreSQL has no implicit cast from any of them to
            ``text``.

        Example:
            assert PostgresqlDialect().is_text_type("character varying") is True
            assert PostgresqlDialect().is_text_type("timestamp") is False
        """
        return normalized_type_name(data_type) in _TEXT_TYPES

    def mean_expression(self, quoted_column: str, data_type: str) -> str:
        """Return the ``AVG`` expression, casting ``money`` through ``numeric``.

        PostgreSQL has no ``AVG(money)`` at all -- ``ERROR: function
        avg(money) does not exist`` -- so a plain ``money`` column needs its
        value read as ``numeric`` first. Every other mean-supporting type
        averages directly.

        Args:
            quoted_column: An already-quoted column reference.
            data_type: The column's declared type.

        Returns:
            ``AVG(CAST(<column> AS NUMERIC))`` for ``money``, otherwise
            ``AVG(<column>)``.

        Example:
            assert (
                PostgresqlDialect().mean_expression('"price"', "money")
                == 'AVG(CAST("price" AS NUMERIC))'
            )
        """
        if normalized_type_name(data_type) == "money":
            return f"AVG(CAST({quoted_column} AS NUMERIC))"
        return f"AVG({quoted_column})"

    def normalized_text_expression(self, quoted_column: str) -> str:
        """Fold case and surrounding whitespace for a consistency comparison.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            ``LOWER(TRIM(<column>))``.

        Example:
            expression = dialect.normalized_text_expression('"city"')
        """
        return f"LOWER(TRIM({quoted_column}))"

    def char_length_sql(self, column_sql: str) -> str:
        """Return the honest character-count expression for this engine.

        PostgreSQL's ``CHAR_LENGTH`` counts characters, not bytes
        (``octet_length`` is the byte count), trailing spaces included --
        nothing to compensate for.

        Args:
            column_sql: An already-quoted column reference.

        Returns:
            ``CHAR_LENGTH(<column>)``.

        Example:
            assert PostgresqlDialect().char_length_sql('"c"') == 'CHAR_LENGTH("c")'
        """
        return f"CHAR_LENGTH({column_sql})"

    def stddev_sql(self, quoted_column: str) -> str:
        """Return the sample standard deviation (``STDDEV_SAMP``).

        PostgreSQL's sample standard deviation over the column's values --
        the ``n - 1`` denominator, the usual choice for a sample of a
        larger population.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            ``STDDEV_SAMP(<column>)``.

        Example:
            assert PostgresqlDialect().stddev_sql('"x"') == 'STDDEV_SAMP("x")'
        """
        return f"STDDEV_SAMP({quoted_column})"

    def numeric_value_sql(self, quoted_column: str, data_type: str) -> str:
        """Cast ``money`` through ``numeric``; every other numeric type as-is.

        PostgreSQL has no ``STDDEV_SAMP(money)`` and no ``money = 0``
        operator, so a money column must be read ``CAST(... AS NUMERIC)``
        before the profiler's numeric counters and spread touch it — the same
        cast :meth:`mean_expression` applies for ``AVG(money)``.

        Args:
            quoted_column: An already-quoted column reference.
            data_type: The column's declared type.

        Returns:
            ``CAST(<column> AS NUMERIC)`` for money, otherwise the column.

        Example:
            assert (
                PostgresqlDialect().numeric_value_sql('"price"', "money")
                == 'CAST("price" AS NUMERIC)'
            )
        """
        if normalized_type_name(data_type) == "money":
            return f"CAST({quoted_column} AS NUMERIC)"
        return quoted_column

    def exact_text_expression(self, quoted_column: str) -> str:
        """Force a byte-exact comparison regardless of the column's collation.

        ``COLLATE "C"`` is PostgreSQL's byte-comparison collation, always
        available regardless of what locale the database or column was
        created with. The ``CAST`` to ``text`` is what lets this apply to
        ``citext``, whose whole purpose is case-insensitive comparison and
        which would otherwise ignore the collation override.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            ``CAST(<column> AS TEXT) COLLATE "C"``.

        Example:
            expression = PostgresqlDialect().exact_text_expression('"city"')
            assert expression == 'CAST("city" AS TEXT) COLLATE "C"'
        """
        return f'CAST({quoted_column} AS TEXT) COLLATE "C"'

    def approximate_distinct_expression(self, quoted_column: str) -> str | None:
        """Report that stock PostgreSQL has no approximate distinct count.

        Args:
            quoted_column: An already-quoted column reference (unused).

        Returns:
            Always ``None``. Approximate distinct counting on PostgreSQL
            requires an extension (``postgresql-hll``, ``datasketches``)
            that DQT cannot assume is installed, and guessing wrong would
            turn a slow query into a failing one. A caller that wants
            approximation on PostgreSQL must configure it explicitly; that
            is a separate decision, deliberately not made here.

        Example:
            assert PostgresqlDialect().approximate_distinct_expression('"c"') is None
        """
        return None


# The single PostgreSQL dialect instance; dialects are stateless.
POSTGRESQL = PostgresqlDialect()

__all__ = [
    "COLUMN_METADATA_SQL",
    "POSTGRESQL",
    "PostgresqlDialect",
]
