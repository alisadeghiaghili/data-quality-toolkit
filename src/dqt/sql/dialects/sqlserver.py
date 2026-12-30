"""
dqt.sql.dialects.sqlserver
==========================

The Microsoft SQL Server dialect: bracket-delimited identifiers, ``TOP (n)``
row limiting, ``INFORMATION_SCHEMA`` introspection restricted to base tables,
``APPROX_COUNT_DISTINCT``, and an explicit refusal to pretend it has regular
expressions.

Driver. ``pyodbc``, installed via the ``sqlserver`` extra. It is imported
inside :meth:`SqlServerDialect.connect`, never at module import time, so that
``import dqt`` works on a machine that has never heard of ODBC.

Three ways SQL Server differs structurally, not cosmetically, from the two
dialects DQT already supported — these are the reasons this dialect exists as
a third implementation rather than a configuration of an existing one:

1. **Identifier delimiters are asymmetric.** ``[name]``, with ``]`` doubled.
   The shared "double the quote character" algorithm the other two dialects
   use does not apply.
2. **The row limit is a prefix, not a suffix.** ``SELECT TOP (n) ...``, not
   ``... LIMIT n``. A dialect layer that only varied strings could not
   express this.
3. **There is no regular-expression operator at all.** Not a different
   spelling of one — none. See
   :meth:`SqlServerDialect.regex_not_matching_predicate`.

Exercised against a real server. `GATE-02` added a live SQL Server 2022
service to CI, with the ODBC driver and the ``sqlserver`` extra installed, and
runs ``tests/integration/test_sqlserver.py`` plus the four-hash read-only
proof against it on every push. So :meth:`SqlServerDialect.connect` and
:meth:`SqlServerDialect.fetch_column_metadata` are covered by a live
connection, not only by unit tests over hand-written expected strings.

What that proof establishes is narrower than "SQL Server is safe", and the
distinction is the point of this module. The four-hash test asserts that a
write **does land** through an advisory read-only connection here — it
documents the hole rather than closing it. Read
:attr:`~dqt.sql.dialects.base.ReadOnlyEnforcement.ADVISORY` and connect with
a read-only login.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from dqt.common.models import ConnectionConfig
from dqt.exceptions import ConnectionConfigError, RuleEvaluationError
from dqt.sql.dialects.base import (
    ColumnMetadata,
    ForeignKeyMetadata,
    ReadOnlyEnforcement,
    ReadOnlyProbeResult,
    _group_foreign_key_rows,
    ansi_select_aggregates_sql,
    normalized_type_name,
    validate_row_limit,
)

# ODBC 3.x connection attributes, by their numeric values from the ODBC
# specification's sqlext.h. They are spelled out numerically rather than taken
# from `pyodbc`'s namespace deliberately: the numbers are fixed by the ODBC
# standard and verifiable against it, whereas which SQL_* constants a given
# pyodbc build re-exports is a property of that build. Getting an attribute
# name wrong would surface as an AttributeError on a code path this repository
# cannot execute.
ODBC_SQL_ATTR_ACCESS_MODE = 101
ODBC_SQL_MODE_READ_ONLY = 1

# The ODBC driver assumed when a DSN does not name one. Driver 18 is the
# current Microsoft release; naming a default keeps the common DSN short
# without hiding which driver was chosen -- it appears in the generated
# connection string.
DEFAULT_ODBC_DRIVER = "ODBC Driver 18 for SQL Server"

# Query parameters this dialect understands in an ``mssql://`` DSN. Anything
# else is rejected rather than forwarded: ODBC connection strings are
# semicolon-delimited key/value pairs, so silently passing arbitrary
# user-supplied text into one would be a connection-string injection.
SUPPORTED_DSN_QUERY_KEYS = ("driver", "encrypt", "trust_server_certificate")

#: Foreign keys from the ``sys`` catalogue. ``constraint_column_id`` is the
#: ordering that keeps a composite key's child and parent columns aligned.
FOREIGN_KEY_METADATA_SQL = """
    SELECT
        fk.name AS constraint_name,
        SCHEMA_NAME(child.schema_id) AS table_schema,
        child.name AS table_name,
        cchild.name AS column_name,
        SCHEMA_NAME(parent.schema_id) AS referenced_schema,
        parent.name AS referenced_table,
        cparent.name AS referenced_column
    FROM sys.foreign_keys AS fk
    JOIN sys.foreign_key_columns AS fkc ON fkc.constraint_object_id = fk.object_id
    JOIN sys.tables AS child ON child.object_id = fk.parent_object_id
    JOIN sys.tables AS parent ON parent.object_id = fk.referenced_object_id
    JOIN sys.columns AS cchild
      ON cchild.object_id = fkc.parent_object_id AND cchild.column_id = fkc.parent_column_id
    JOIN sys.columns AS cparent
      ON cparent.object_id = fkc.referenced_object_id
     AND cparent.column_id = fkc.referenced_column_id
    ORDER BY fk.name, fkc.constraint_column_id
"""

# Base tables only (views excluded, matching the other two dialects), system
# schemas excluded, ordered so discovery output is deterministic.
# Primary-key columns are LEFT JOINed so a table without a key still returns
# its columns rather than vanishing from discovery (NEW-M).
COLUMN_METADATA_SQL = """
                SELECT
                    c.TABLE_SCHEMA,
                    c.TABLE_NAME,
                    c.COLUMN_NAME,
                    c.DATA_TYPE,
                    c.IS_NULLABLE,
                    CASE WHEN k.COLUMN_NAME IS NULL THEN 0 ELSE 1 END
                        AS IS_PRIMARY_KEY
                FROM INFORMATION_SCHEMA.COLUMNS AS c
                LEFT JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS AS tc
                  ON tc.TABLE_SCHEMA = c.TABLE_SCHEMA
                 AND tc.TABLE_NAME = c.TABLE_NAME
                 AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
                LEFT JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS k
                  ON k.CONSTRAINT_NAME = tc.CONSTRAINT_NAME
                 AND k.TABLE_SCHEMA = c.TABLE_SCHEMA
                 AND k.TABLE_NAME = c.TABLE_NAME
                 AND k.COLUMN_NAME = c.COLUMN_NAME
                JOIN INFORMATION_SCHEMA.TABLES AS t
                  ON t.TABLE_CATALOG = c.TABLE_CATALOG
                 AND t.TABLE_SCHEMA = c.TABLE_SCHEMA
                 AND t.TABLE_NAME = c.TABLE_NAME
                WHERE t.TABLE_TYPE = 'BASE TABLE'
                  AND c.TABLE_SCHEMA NOT IN ('sys', 'INFORMATION_SCHEMA')
                ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION
                """


def odbc_connection_string(dsn: str) -> str:
    """Translate an ``mssql://`` DSN into an ODBC connection string.

    DQT's DSNs are URLs; ``pyodbc`` wants semicolon-delimited ODBC key/value
    pairs. This is the whole of that translation, kept as a pure function so
    it can be tested against hand-written expected strings without a driver
    or a server.

    The accepted form is::

        mssql://[user[:password]@]host[:port]/database[?key=value&...]

    with ``sqlserver://`` accepted as an alias. When no user is given,
    ``Trusted_Connection=yes`` is emitted so the connection uses Windows
    integrated authentication. Recognised query keys are listed in
    ``SUPPORTED_DSN_QUERY_KEYS``.

    Args:
        dsn: The DSN to translate.

    Returns:
        An ODBC connection string, with keys emitted in a fixed order
        (``DRIVER``, ``SERVER``, ``DATABASE``, credentials, then options) so
        the output is deterministic and testable.

    Raises:
        ValueError: If the DSN does not use an ``mssql``/``sqlserver``
            scheme, names no host or no database, carries a query key that is
            not in ``SUPPORTED_DSN_QUERY_KEYS``, or carries a value
            containing ``;``, ``{`` or ``}`` — those characters would let a
            value break out of its ODBC key/value pair.

    Example:
        connection_string = odbc_connection_string("mssql://sa:pw@localhost:1433/dqt")
        assert "SERVER=localhost,1433" in connection_string
        assert "DATABASE=dqt" in connection_string
    """
    parts = urlsplit(dsn)
    if parts.scheme not in ("mssql", "sqlserver"):
        raise ConnectionConfigError(
            f"SQL Server DSN must use the 'mssql' or 'sqlserver' scheme, got {dsn!r}."
        )
    if not parts.hostname:
        raise ConnectionConfigError(f"SQL Server DSN names no host: {dsn!r}.")
    database = parts.path.lstrip("/")
    if not database:
        raise ConnectionConfigError(f"SQL Server DSN names no database: {dsn!r}.")

    options = {key.lower(): value for key, value in parse_qsl(parts.query, keep_blank_values=True)}
    unsupported = sorted(set(options) - set(SUPPORTED_DSN_QUERY_KEYS))
    if unsupported:
        raise ValueError(
            f"Unsupported SQL Server DSN query parameter(s): {', '.join(unsupported)}. "
            f"Supported: {', '.join(SUPPORTED_DSN_QUERY_KEYS)}."
        )

    username = unquote(parts.username) if parts.username else None
    password = unquote(parts.password) if parts.password else None
    server = parts.hostname if parts.port is None else f"{parts.hostname},{parts.port}"

    pairs: list[tuple[str, str]] = [
        ("DRIVER", options.get("driver", DEFAULT_ODBC_DRIVER)),
        ("SERVER", server),
        ("DATABASE", database),
    ]
    if username is None:
        pairs.append(("Trusted_Connection", "yes"))
    else:
        pairs.append(("UID", username))
        pairs.append(("PWD", password or ""))
    pairs.append(("Encrypt", options.get("encrypt", "yes")))
    pairs.append(("TrustServerCertificate", options.get("trust_server_certificate", "no")))

    for key, value in pairs:
        if any(character in value for character in ";{}"):
            raise ValueError(
                f"SQL Server DSN value for {key} must not contain ';', '{{' or '}}'; "
                "those characters would break out of the ODBC connection string."
            )
    return ";".join(
        f"{key}={{{value}}}" if key == "DRIVER" else f"{key}={value}" for key, value in pairs
    )


def read_only_connect_attributes(read_only: bool) -> dict[int, int]:
    """Return the ODBC pre-connection attributes for a read-only request.

    Kept separate from :meth:`SqlServerDialect.connect` so the decision can
    be tested without ``pyodbc`` installed — which matters here more than
    elsewhere, because this is the one dialect whose read-only story is
    weaker than DQT's other two and therefore the one most worth pinning
    down in a test.

    Args:
        read_only: Whether the caller asked for a read-only connection.

    Returns:
        ``{ODBC_SQL_ATTR_ACCESS_MODE: ODBC_SQL_MODE_READ_ONLY}`` when
        *read_only* is true, otherwise an empty mapping. The attribute is a
        **hint**: the ODBC specification permits a driver to accept it and
        still allow writes, and the SQL Server driver does not enforce it at
        the server. It is set because it costs nothing and some tools honour
        it, not because it constitutes enforcement — see
        :attr:`SqlServerDialect.read_only_enforcement`.

    Example:
        assert read_only_connect_attributes(False) == {}
        assert read_only_connect_attributes(True) == {101: 1}
    """
    if not read_only:
        return {}
    return {ODBC_SQL_ATTR_ACCESS_MODE: ODBC_SQL_MODE_READ_ONLY}


#: Types this dialect can average. ``integer`` is accepted as a synonym for ``int``;
#: ``INFORMATION_SCHEMA`` reports ``int``, but a hand-written config may not.
_NUMERIC_TYPES: frozenset[str] = frozenset(
    {
        "tinyint",
        "smallint",
        "int",
        "integer",
        "bigint",
        "decimal",
        "numeric",
        "float",
        "real",
        "money",
        "smallmoney",
    }
)

#: Types this dialect cannot order. ``text`` and ``ntext`` are the deprecated LOB types, and ``MIN``
#: over either is an error -- which is why this question is asked of the
#: dialect at all. Use ``varchar(max)`` instead; that one orders fine.
#: ``bit`` is here (`NEW-AF`) because ``MIN``/``MAX`` over it is
#: ``Msg 8117: Operand data type bit is invalid for min operator.``.
_UNORDERED_TYPES: frozenset[str] = frozenset(
    {
        "varbinary",
        "binary",
        "image",
        "text",
        "ntext",
        "xml",
        "geography",
        "geometry",
        "hierarchyid",
        "sql_variant",
        "blob",
        "bit",
    }
)

#: Types this dialect cannot compare for equality at all, so ``COUNT(DISTINCT
#: ...)`` over them fails outright (`NEW-AF`) with ``Msg 8117: Operand data
#: type ... is invalid for count operator.``. Deliberately a *different* set
#: from ``_UNORDERED_TYPES``: ``varbinary``/``binary`` are excluded there for
#: ordering but do support a distinct count.
_NO_DISTINCT_TYPES: frozenset[str] = frozenset(
    {
        "text",
        "ntext",
        "image",
        "xml",
        "geography",
        "geometry",
    }
)


#: Process-lifetime capability cache: DSN -> does this server answer the
#: REGEXP_LIKE probe? Capability is a property of the server installation,
#: not of the run, so one metadata connection per DSN per process serves
#: every regex rule. What is cached is an *answer* ("absent"); what is
#: never cached is a failure that is not an answer (connectivity, or a
#: server whose function behaves unexpectedly). A server upgraded
#: mid-process is re-probed by the next process — documented, not
#: silently stale.
_REGEXP_LIKE_CACHE: dict[str, bool] = {}

#: The probe statement: fixed literals only, no user input ever reaches it.
#: Two assertions in one round-trip pin the semantics the native predicate
#: depends on, not merely the function name — a matching pair must answer
#: truthy and a non-matching pair falsy. A swapped argument order would
#: still *execute* (both arguments are strings) and would answer 0/1 here,
#: failing loudly instead of earning the native predicate.
_REGEXP_LIKE_PROBE_SQL = (
    "SELECT REGEXP_LIKE('a@b.com', '^[^@]+@[^@]+\\.[^@]+$'), "
    "REGEXP_LIKE('xyz', '^[^@]+@[^@]+\\.[^@]+$')"
)


def _probe_regexp_like(
    connection_config: ConnectionConfig,
    pyodbc_module: Any | None = None,
) -> bool:
    """Ask one DSN's server whether it can run DQT's REGEXP_LIKE predicate.

    A capability probe, not a version check (owner directive, 2026-12-15:
    «نباید محدود به ورژن سرور باشی» — you must be version-agnostic): the
    server is asked what it can *do*. One harmless SELECT verifies
    ``REGEXP_LIKE`` in the exact shape
    :meth:`SqlServerDialect.regex_not_matching_predicate` emits, and only
    a server that demonstrates those semantics earns the native predicate.

    The answers, and the one thing each is not:

    - The probe statement errors means ``False``, cached. The function is
      absent; the named refusal stands. Measured: the owner's SQL Server
      2019 Enterprise answers error 195 ("not a recognized built-in
      function name") to all four ``REGEXP_*`` names (2026-12-15); the CI's
      2022 container refuses identically —
      ``test_a_regex_rule_is_refused_rather_than_silently_passing`` runs
      the probe path on every CI run.
    - The probe executes but answers wrong raises
      :class:`~dqt.exceptions.RuleEvaluationError`, uncached. A
      plausible-but-different capability is worse than none.
    - A connection that cannot open raises
      :class:`~dqt.exceptions.RuleEvaluationError`, uncached.
      Connectivity is not a capability answer.
    - No ``pyodbc`` installed means ``False``, uncached: DQT cannot reach
      this server at all, and the standard refusal is the honest
      behaviour it always was.

    Args:
        connection_config: The DSN to probe. Its ``driver`` / ``encrypt`` /
            ``trust_server_certificate`` options and its ``read_only``
            hint apply through the same translation the real connection
            uses.
        pyodbc_module: Test seam — a module-shaped stand-in. ``None``
            (production) imports the real driver lazily.

    Returns:
        ``True`` when the server demonstrated the exact predicate
        semantics; ``False`` when it lacks the function or the driver.

    Raises:
        RuleEvaluationError: On connectivity failure or unexpected probe
            semantics — the two cases that are not capability answers.

    Example:
        capable = _probe_regexp_like(config)  # doctest: +SKIP
    """
    cached = _REGEXP_LIKE_CACHE.get(connection_config.dsn)
    if cached is not None:
        return cached
    if pyodbc_module is None:
        try:
            import pyodbc as driver
        except ImportError:
            return False
        pyodbc_module = driver
    try:
        connection = pyodbc_module.connect(
            odbc_connection_string(connection_config.dsn),
            autocommit=True,
            timeout=10,
            attrs_before=read_only_connect_attributes(connection_config.read_only),
        )
    except pyodbc_module.Error as exc:
        raise RuleEvaluationError(
            f"SQL Server regex capability probe could not connect to "
            f"{connection_config.dsn.split('@')[-1]}: {exc}. Connectivity is "
            "not a capability answer; the probe did not run."
        ) from exc
    try:
        cursor = connection.cursor()
        cursor.execute(_REGEXP_LIKE_PROBE_SQL)
        row = cursor.fetchone()
    except pyodbc_module.Error:
        _REGEXP_LIKE_CACHE[connection_config.dsn] = False
        return False
    finally:
        connection.close()
    if row is None or not (bool(row[0]) and not bool(row[1])):
        raise RuleEvaluationError(
            "SQL Server answered the REGEXP_LIKE probe with "
            f"{row!r}, expected a truthy then a falsy answer for the "
            "(matching, non-matching) pairs. The function exists but does "
            "not demonstrate the semantics DQT's native predicate requires "
            "— refusing rather than guessing."
        )
    _REGEXP_LIKE_CACHE[connection_config.dsn] = True
    return True


class SqlServerDialect:
    """SQL Server's implementation of the ``Dialect`` protocol.

    Attributes:
        name: Always ``"sqlserver"``. Both the ``mssql://`` and
            ``sqlserver://`` DSN schemes resolve to it.
        parameter_placeholder: Always ``"?"`` — ``pyodbc`` uses the ``qmark``
            paramstyle, the same as ``sqlite3``.
        read_only_enforcement: ``ADVISORY``, and this is the one place in
            DQT where that value is used. SQL Server has no equivalent of
            SQLite's ``mode=ro`` or PostgreSQL's read-only session: the ODBC
            access-mode attribute is a hint the driver may ignore, and
            ``ApplicationIntent=ReadOnly`` only routes to an availability
            group's readable secondary rather than forbidding writes. On this
        dialect, ``read_only=True`` therefore rests on DQT's own refusal
        to build mutating SQL plus the privileges of the login the
        operator supplies. Grant that login ``db_datareader`` and nothing
        more. Because the guarantee rests on the login, :meth:`probe_read_only`
        asks the server what the login can actually write, and
        :func:`dqt.sql._connect.get_connection` reports the finding with its
        warning — or stays silent when the probe verifies the login truly
        cannot write. ``examples/mssql_read_only_login.sql`` sets up such a
        login.

    Example:
        dialect = SqlServerDialect()
        assert dialect.quote_identifier("orders") == "[orders]"
    """

    name = "sqlserver"
    #: %%physloc%% is likewise physical and moves. A primary key is required.
    physical_row_locator: str | None = None

    parameter_placeholder = "?"
    read_only_enforcement = ReadOnlyEnforcement.ADVISORY

    def connect(self, connection_config: ConnectionConfig) -> Any:
        """Open a ``pyodbc`` connection to SQL Server.

        Autocommit is left off so that nothing reaches the server implicitly,
        and the ODBC read-only access-mode hint is applied when
        ``connection_config.read_only`` is true. Read
        :attr:`read_only_enforcement` before relying on that hint: unlike
        DQT's other two dialects, it is not enforcement.

        Args:
            connection_config: Validated connection configuration whose DSN
                starts with ``mssql://`` or ``sqlserver://``.

        Returns:
            An open ``pyodbc.Connection`` with ``autocommit`` disabled.

        Raises:
            ImportError: If ``pyodbc`` is not installed. Install it with
                ``pip install 'dqt[sqlserver]'``.
            ValueError: If the DSN cannot be translated — see
                :func:`odbc_connection_string`.

        Example:
            from dqt.common.models import ConnectionConfig

            config = ConnectionConfig(id="wh", dsn="mssql://sa:pw@host/db")
            connection = SqlServerDialect().connect(config)  # requires pyodbc
            connection.close()
        """
        connection_string = odbc_connection_string(connection_config.dsn)
        try:
            import pyodbc
        except ImportError as exc:
            raise ImportError(
                "SQL Server support requires the 'pyodbc' package. "
                "Install it with: pip install 'dqt[sqlserver]'"
            ) from exc
        return pyodbc.connect(
            connection_string,
            autocommit=False,
            attrs_before=read_only_connect_attributes(connection_config.read_only),
        )

    def probe_read_only(self, connection: Any) -> ReadOnlyProbeResult | None:
        """Ask the server what the current login may actually write.

        SQL Server has no driver-level read-only mode, so on this ``ADVISORY``
        dialect the guarantee rests on the login's privileges. The probe turns
        that blanket statement into a per-connection finding: one metadata
        query against ``fn_my_permissions`` at the database scope reports the
        login's *effective* write permissions. No table is touched and no
        write is attempted.

        The scope is stated, not assumed: the probe audits database-level
        effective permissions. Object-level grants (``GRANT INSERT ON
        some_table``) outside that scope are not covered, and the finding
        text says so.

        Args:
            connection: An open DBAPI connection.

        Returns:
            A :class:`~dqt.sql.dialects.base.ReadOnlyProbeResult`. Never
            ``None``: an ADVISORY dialect always has something to ask.

        Raises:
            Exception: Whatever the driver raises for a failed metadata
                query. ``dqt.sql._connect.get_connection`` catches it and
                falls back to the plain advisory warning; a probe must never
                break opening a connection.

        Example:
            result = SQLSERVER.probe_read_only(connection)  # doctest: +SKIP
            assert result is not None
        """
        cursor = connection.cursor()
        cursor.execute(
            "SELECT permission_name FROM fn_my_permissions(NULL, 'DATABASE') "
            "WHERE permission_name IN ('INSERT', 'UPDATE', 'DELETE', 'REFERENCES', "
            "'ALTER', 'CONTROL', 'CREATE TABLE', 'CREATE VIEW', 'CREATE SCHEMA', "
            "'ALTER ANY DATABASE')"
        )
        held = sorted(str(row[0]) for row in cursor.fetchall())
        if held:
            return ReadOnlyProbeResult(
                server_side_enforced=False,
                details=(
                    f"the login holds database-level write permission(s): "
                    f"{', '.join(held)}. For server-side enforcement, connect with "
                    "a login that holds no write permissions -- see "
                    "examples/mssql_read_only_login.sql."
                ),
            )
        return ReadOnlyProbeResult(
            server_side_enforced=True,
            details=(
                "the login holds no database-level write permission in the audited "
                "set; writes through it fail at the server. The probe audits "
                "database-level effective permissions only; object-level grants "
                "outside that scope are not covered."
            ),
        )

    def quote_identifier(self, name: str) -> str:
        """Quote one identifier using T-SQL's bracket delimiters.

        Brackets are used rather than ANSI double quotes because they are
        correct regardless of the session's ``QUOTED_IDENTIFIER`` setting,
        whereas a double-quoted identifier becomes a string literal when that
        setting is ``OFF``.

        The escaping is asymmetric: only the closing bracket can terminate
        the identifier, so only ``]`` is doubled. A ``[`` inside the name is
        an ordinary character.

        Args:
            name: Raw identifier (schema, table, or column name).

        Returns:
            The identifier in brackets, with every embedded ``]`` doubled.

        Example:
            assert SqlServerDialect().quote_identifier("a]b") == "[a]]b]"
        """
        # Asymmetric delimiters: only "]" can terminate the identifier, so
        # only "]" is doubled. This is why the shared, symmetric
        # quote_with_doubled_delimiter helper does not apply to this dialect.
        return "[" + name.replace("]", "]]") + "]"

    def qualified_identifier(self, schema_name: str | None, table_name: str) -> str:
        """Return a bracketed, schema-qualified table reference.

        SQL Server schemas are real, and its default schema is ``dbo``, not
        SQLite's ``main``; no schema name is suppressed here.

        Args:
            schema_name: Schema name, or ``None`` to leave the reference
                unqualified and let the login's default schema resolve it.
            table_name: Table name.

        Returns:
            ``[schema].[table]`` whenever *schema_name* is given, otherwise
            just ``[table]``.

        Example:
            assert SqlServerDialect().qualified_identifier("dbo", "orders") == "[dbo].[orders]"
        """
        if schema_name:
            return f"{self.quote_identifier(schema_name)}.{self.quote_identifier(table_name)}"
        return self.quote_identifier(table_name)

    def fetch_column_metadata(self, connection: Any) -> list[ColumnMetadata]:
        """Read every user column from ``INFORMATION_SCHEMA``.

        Costs exactly one round trip. Views are excluded by the join on
        ``TABLE_TYPE = 'BASE TABLE'``, matching what the SQLite and
        PostgreSQL dialects report.

        Args:
            connection: An open ``pyodbc`` connection.

        Returns:
            Column rows ordered by schema, table, and ordinal position.

        Example:
            rows = SqlServerDialect().fetch_column_metadata(connection)
            assert all(row.schema_name != "sys" for row in rows)
        """
        cursor = connection.cursor()
        try:
            cursor.execute(COLUMN_METADATA_SQL)
            rows = cursor.fetchall()
        finally:
            cursor.close()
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
        """Read foreign keys from ``sys`` catalogue views.

        One query. ``sys.foreign_key_columns`` carries the column ordering
        that keeps a composite key aligned with its parent.

        Args:
            connection: An open SQL Server connection.

        Returns:
            The constraints, with composite keys regrouped.

        Example:
            keys = SqlServerDialect().fetch_foreign_keys(connection)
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
            sql = SqlServerDialect().select_aggregates_sql("[t]", ["COUNT(*)"])
            assert sql == "SELECT COUNT(*) FROM [t]"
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
        """Build a ``SELECT`` bounded by T-SQL's ``TOP (n)`` prefix.

        This is where the dialect abstraction earns its place: the limit is a
        prefix on the projection here and a suffix on the statement in both
        other dialects, so a caller cannot bound its result set by appending
        a string.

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
            ``SELECT TOP (<n>) <expressions> FROM <table> [WHERE ...]`` when
            *limit* is given, otherwise the unbounded statement.

        Raises:
            ValueError: If *expressions* is empty, or *limit* is not positive.

        Example:
            sql = SqlServerDialect().limited_select_sql("[t]", ["*"], limit=5)
            assert sql == "SELECT TOP (5) * FROM [t]"
        """
        validate_row_limit(limit)
        if limit is None:
            statement = ansi_select_aggregates_sql(qualified_table, expressions, where_clause)
        else:
            if not expressions:
                raise ValueError("A SELECT needs at least one expression to project.")
            statement = f"SELECT TOP ({limit}) {', '.join(expressions)} FROM {qualified_table}"
            if where_clause:
                statement = f"{statement} WHERE {where_clause}"
        if order_by:
            statement = f"{statement} ORDER BY {', '.join(order_by)}"
        return statement

    def delete_duplicates_sql(
        self,
        qualified_table: str,
        ranked_sql: str,
        identity_columns: Sequence[str],
    ) -> str:
        """Set-based dedup DELETE for SQL Server: a correlated EXISTS join.

        SQL Server has no physical locator and no row-value ``IN``, so the
        identity columns join the ranked set through EXISTS -- one statement,
        tie-safe because the identity is unique per row.

        Args:
            qualified_table: An already-quoted table reference.
            ranked_sql: The ranked SELECT carrying ``dqt_rank``.
            identity_columns: Already-quoted identity columns.

        Returns:
            The DELETE statement.

        Example:
            sql = SqlServerDialect().delete_duplicates_sql("t", "SELECT 1", ['"id"'])
            assert "EXISTS" in sql
        """
        conditions = " AND ".join(f"sub.{col} = tgt.{col}" for col in identity_columns)
        return (
            f"DELETE tgt FROM {qualified_table} AS tgt WHERE EXISTS "
            f"(SELECT 1 FROM ({ranked_sql}) AS sub "
            f"WHERE sub.dqt_rank > 1 AND {conditions})"
        )

    def streaming_cursor(self, connection: Any) -> Any:
        """A plain pyodbc cursor, which steps lazily already.

        Args:
            connection: An open DBAPI connection.

        Returns:
            The connection's cursor; ``fetchmany`` pulls pages as the
            engine produces them.

        Example:
            cursor = SqlServerDialect().streaming_cursor(connection)
        """
        return connection.cursor()

    def bounded_distinct_select_sql(
        self,
        qualified_table: str,
        quoted_column: str,
        where_clause: str | None,
        limit: int,
    ) -> str:
        """Build a ``SELECT DISTINCT`` bounded by T-SQL's ``TOP (n)``.

        This is where the dialect earns its keep twice over: ``TOP`` is a
        prefix here, *and* T-SQL requires ``DISTINCT`` **before** it —
        ``SELECT DISTINCT TOP (5) [d] FROM [t]``. Embedding ``DISTINCT``
        into :meth:`limited_select_sql`'s expression slot would compose
        ``SELECT TOP (5) DISTINCT [d]``, which SQL Server refuses; the
        suffix dialects (PostgreSQL, SQLite) carry ``DISTINCT`` in the
        expression slot instead, so a shared string could not serve both.

        Args:
            qualified_table: An already-quoted table reference.
            quoted_column: The already-quoted column to distinct over.
            where_clause: Optional predicate body, without ``WHERE``.
            limit: Maximum distinct rows to return.

        Returns:
            The assembled statement with ``TOP (<n>)`` after ``DISTINCT``.

        Raises:
            ValueError: If *limit* is not positive.

        Example:
            sql = SqlServerDialect().bounded_distinct_select_sql("[t]", "[d]", None, 5)
            assert sql == "SELECT DISTINCT TOP (5) [d] FROM [t]"
        """
        validate_row_limit(limit)
        statement = f"SELECT DISTINCT TOP ({limit}) {quoted_column} FROM {qualified_table}"
        if where_clause:
            statement = f"{statement} WHERE {where_clause}"
        return statement

    def supports_date_gap(self, data_type: str) -> bool:
        """Whether the coverage walk can fetch and walk this type's dates.

        SQL Server has a true ``date`` type, and v1's settled semantics
        walk date columns only: every other type is refused by name, the
        ``datetime`` family included — day-truncating a ``datetime2`` is
        a settled semantics decision (which day boundary, which frame),
        not a v1 guess.

        Args:
            data_type: The column's declared type.

        Returns:
            ``True`` only for the ``date`` type.

        Example:
            assert SqlServerDialect().supports_date_gap("date") is True
            assert SqlServerDialect().supports_date_gap("datetime2") is False
        """
        return normalized_type_name(data_type) == "date"

    def quarantine_table_ddl(
        self, source_ref: str, dest_ref: str, evidence_columns: Sequence[str]
    ) -> tuple[str, ...]:
        """Create the destination as a type-exact copy, then add evidence.

        T-SQL's ``SELECT * INTO`` copies every column definition exactly —
        lengths, precision, nullability — without copying constraints,
        which is what a destination wants. A hand-written CREATE from the
        discovered type name would not work: the catalogue reports
        ``nvarchar`` without a length, and a guessed length truncates.
        ``ALTER TABLE ADD`` takes no ``COLUMN`` keyword in T-SQL, and the
        evidence columns are ``NVARCHAR(MAX)``: T-SQL's ``TEXT`` is
        deprecated, and an ISO-8601 string timestamp sorts, is
        unambiguous across engines, and binds without a driver-specific
        datetime adapter. (``TIMESTAMP`` in T-SQL is a *rowversion*, not a
        date — naming the evidence column that would have been a row
        version counter, not a moment.)

        Args:
            source_ref: The already-qualified source table.
            dest_ref: The already-qualified destination table.
            evidence_columns: The evidence column names, in order.

        Returns:
            The SELECT INTO statement, then one ALTER per evidence column.

        Example:
            statements = SqlServerDialect().quarantine_table_ddl(
                "[s]", "[d]", ["a"]
            )
            assert statements[0].startswith("SELECT")
        """
        return (
            f"SELECT * INTO {dest_ref} FROM {source_ref} WHERE 1=0",
            *(
                f"ALTER TABLE {dest_ref} ADD {self.quote_identifier(name)} NVARCHAR(MAX)"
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
        # TOP on the projection and NEWID() for the shuffle: T-SQL has
        # neither LIMIT nor RANDOM(), which is the whole reason this is a
        # dialect method rather than a shared string.
        order = " ORDER BY NEWID()" if strategy == "random" else ""
        return f"(SELECT TOP ({limit}) * FROM {qualified_table}{order}) AS dqt_sample"

    def regex_not_matching_predicate(
        self,
        quoted_column: str,
        pattern: str,
        connection_config: ConnectionConfig | None = None,
    ) -> str:
        """Match natively when the server proves it can; refuse by name otherwise.

        T-SQL has no regular-expression operator of its own, and "what
        version is the server?" is the wrong question to ask about one —
        the owner's directive, 2026-12-15: «باید ورژن آگناستیک باشی»
        (you must be version-agnostic). The right question is what the
        server can *do*, and :func:`_probe_regexp_like` asks exactly it:
        one harmless SELECT verifies ``REGEXP_LIKE`` in the precise shape
        this method emits — a matching pair answers truthy, a
        non-matching pair falsy. A server that demonstrates those
        semantics earns the native predicate
        ``<col> IS NOT NULL AND NOT REGEXP_LIKE(<col>, ?)`` — the same
        explicit NULL guard and single bound placeholder the SQLite and
        PostgreSQL predicates carry. A server that does not (measured:
        the owner's SQL Server 2019 Enterprise answers error 195 to all
        four ``REGEXP_*`` names, 2026-12-15; the CI's 2022 container
        refuses identically) keeps the named refusal below, byte-identical
        to the behaviour that existed before probing.

        The refusal is a documented position, not an oversight: T-SQL's
        ``LIKE`` is a wildcard matcher, not a regular-expression engine,
        and mapping a regex onto it would silently change what a ``regex``
        rule means (collation-dependent case, no character classes, and a
        binary workaround that breaks Unicode — Persian included).
        ``docs/BACKLOG.md`` (NEW-O) records the full analysis. Because
        :func:`dqt.sql.rules._evaluate_rule` converts an evaluation
        exception into an ``error``-severity ``DQIssue``, the refusal's
        visible effect is an explicit error naming the limitation, per
        target — never zero violations, never every row violating.

        Honesty note, per ``docs/HONESTY-GATE.md``: no live server with
        ``REGEXP_LIKE`` has been available to DQT — the 2025 reports
        remain reports. The native branch is proven by injection
        (``tests/unit/sql/test_regex_capability.py``: stub probe, semantic
        assertions, engine threading), and the probe itself is the
        verification: the first server that has the function is checked
        against its exact semantics before any rule uses it, and a server
        whose function answers differently is refused loudly, never
        trusted silently.

        Args:
            quoted_column: An already-quoted column reference.
            pattern: Regular expression source. Not validated here — the
                server is the authority on ``REGEXP_LIKE`` syntax, and
                pre-validating with Python's :mod:`re` would reject
                patterns the server accepts (the PostgreSQL reasoning).
                Bound as a parameter by the caller, never interpolated.
            connection_config: The DSN this predicate will run against, or
                None. With None no probe can run and the refusal stands —
                the two-argument call every caller used before probing
                existed keeps working unchanged.

        Returns:
            The native predicate, when and only when the probe verified
            the server.

        Raises:
            RuleEvaluationError: Always, unless the probe verified the
                server. Re-homed onto the package hierarchy by `DQT-09`;
                it still inherits ``ValueError``, so callers written
                against the previous behaviour are unaffected.

        Example:
            import pytest

            with pytest.raises(RuleEvaluationError, match="no regular-expression"):
                SqlServerDialect().regex_not_matching_predicate("[e]", "^a")
        """
        if connection_config is not None and _probe_regexp_like(connection_config):
            return (
                f"{quoted_column} IS NOT NULL AND "
                f"NOT REGEXP_LIKE({quoted_column}, {self.parameter_placeholder})"
            )
        raise RuleEvaluationError(
            "SQL Server has no regular-expression operator, so DQT cannot evaluate a "
            "'regex' rule against it. T-SQL's LIKE is a wildcard matcher, not a "
            "regular-expression engine, and translating one into the other would "
            "answer a different question while looking like it answered this one: "
            "LIKE's case behaviour follows the database collation (defaults are "
            "case-insensitive, where DQT's regex semantics are case-sensitive), "
            "character classes such as [^@] have no LIKE equivalent, and forcing "
            "binary comparison to restore case breaks the '_' wildcard for "
            "multi-byte text. Use a 'range', 'NOT NULL' or 'UNIQUE' rule here "
            "instead, or evaluate regex rules against a PostgreSQL target."
        )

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
            ``False`` for the deprecated LOB types (``text``, ``ntext``,
            ``image``) and for ``xml``, ``geography`` and ``geometry``, none
            of which SQL Server will compare for equality --
            ``COUNT(DISTINCT ...)`` over any of them raises ``Msg 8117``.
            ``True`` otherwise, including for ``varbinary``/``binary``, which
            are comparable even though they do not order.

        Example:
            assert SqlServerDialect().supports_distinct("xml") is False
            assert SqlServerDialect().supports_distinct("varbinary") is True
        """
        return normalized_type_name(data_type) not in _NO_DISTINCT_TYPES

    def is_text_type(self, data_type: str) -> bool:
        """Whether this type is one of SQL Server's character types.

        Args:
            data_type: The column's declared type.

        Returns:
            ``True`` for ``char``, ``varchar``, ``nchar`` and ``nvarchar``.
            ``False`` for ``text``/``ntext`` (the deprecated LOB types,
            already excluded from bounds and distinct counting entirely) and
            for every non-character type.

        Example:
            assert SqlServerDialect().is_text_type("nvarchar") is True
            assert SqlServerDialect().is_text_type("datetime2") is False
        """
        return normalized_type_name(data_type) in {"char", "varchar", "nchar", "nvarchar"}

    def mean_expression(self, quoted_column: str, data_type: str) -> str:
        """Return the ``AVG`` expression, cast through ``FLOAT`` to avoid integer arithmetic.

        Bare ``AVG`` over an integer column truncates towards the integer --
        ``AVG(1, 2)`` is ``1``, not ``1.5`` -- and can overflow its
        accumulator once the sum passes the ``int`` range (``Msg 8115``).
        Casting to ``FLOAT`` first avoids both, and does so for every
        mean-supporting type here, not only the integer ones, so the
        expression is the same regardless of *data_type*.

        Args:
            quoted_column: An already-quoted column reference.
            data_type: The column's declared type (unused; the cast is the
                same for every type this is called for).

        Returns:
            ``AVG(CAST(<column> AS FLOAT))``.

        Example:
            assert (
                SqlServerDialect().mean_expression("[n]", "int")
                == "AVG(CAST([n] AS FLOAT))"
            )
        """
        return f"AVG(CAST({quoted_column} AS FLOAT))"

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

        T-SQL's ``LEN`` strips *trailing* spaces, so ``LEN('abc ')`` is 3
        where the value has four characters. Appending a character that can
        never be a trailing space makes the count honest again:
        ``LEN('abc ' + N'x')`` is 5, minus the 1 appended is 4. ``N'x'``
        keeps the concatenation in nvarchar space, where Persian characters
        survive the literal's implicit conversion untouched. NULL in, NULL
        out -- ``LEN(NULL + N'x')`` is NULL.

        Args:
            column_sql: An already-quoted column reference.

        Returns:
            ``LEN(<column> + N'x') - 1``.

        Example:
            assert SqlServerDialect().char_length_sql("[c]") == "LEN([c] + N'x') - 1"
        """
        return f"LEN({column_sql} + N'x') - 1"

    def stddev_sql(self, quoted_column: str) -> str:
        """Return the sample standard deviation (``STDEV``).

        T-SQL's ``STDEV`` is the sample standard deviation (the ``n - 1``
        denominator), matching PostgreSQL's ``STDDEV_SAMP``.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            ``STDEV(<column>)``.

        Example:
            assert SqlServerDialect().stddev_sql('"x"') == 'STDEV("x")'
        """
        return f"STDEV({quoted_column})"

    def numeric_value_sql(self, quoted_column: str, data_type: str) -> str:
        """Return the column unchanged.

        SQL Server's ``money`` takes the ordinary comparison operators and
        ``STDEV`` directly (its integration profile runs a money column with
        no cast), so no type here needs one.

        Args:
            quoted_column: An already-quoted column reference.
            data_type: The column's declared type (unused).

        Returns:
            The column reference, unchanged.

        Example:
            assert SqlServerDialect().numeric_value_sql('"x"', "int") == '"x"'
        """
        return quoted_column

    def exact_text_expression(self, quoted_column: str) -> str:
        """Force a byte-exact comparison regardless of the column's collation.

        SQL Server's default collations are case-insensitive
        (``*_CI_AS``), under which ``'Tehran'`` and ``'tehran'`` are already
        one value to ``COUNT(DISTINCT ...)``. Casting to ``VARBINARY(MAX)``
        compares the underlying bytes instead of the collated text, which is
        sensitive to case and trailing whitespace regardless of the column's
        collation. Verified against a live SQL Server 2022 instance: a
        ``#temp`` table holding ``'Tehran'``, ``'tehran'`` and ``'Tehran '``
        under the default collation reports a raw distinct count of ``1``
        and a ``VARBINARY(MAX)`` distinct count of ``3``.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            ``CAST(<column> AS VARBINARY(MAX))``.

        Example:
            expression = SqlServerDialect().exact_text_expression("[city]")
            assert expression == "CAST([city] AS VARBINARY(MAX))"
        """
        return f"CAST({quoted_column} AS VARBINARY(MAX))"

    def approximate_distinct_expression(self, quoted_column: str) -> str | None:
        """Return SQL Server's built-in approximate distinct count.

        ``APPROX_COUNT_DISTINCT`` (SQL Server 2019 and later) is a
        HyperLogLog-backed estimate with a documented error bound, intended
        for exactly the case DQT cares about: a distinct count over a large
        column where an exact ``COUNT(DISTINCT ...)`` is too expensive.

        Args:
            quoted_column: An already-quoted column reference.

        Returns:
            ``APPROX_COUNT_DISTINCT(<column>)``. This is the only dialect of
            the three that returns an expression rather than ``None``, which
            is why the protocol returns an optional rather than assuming the
            capability is universal.

        Example:
            expression = SqlServerDialect().approximate_distinct_expression("[c]")
            assert expression == "APPROX_COUNT_DISTINCT([c])"
        """
        return f"APPROX_COUNT_DISTINCT({quoted_column})"


# The single SQL Server dialect instance; dialects are stateless.
SQLSERVER = SqlServerDialect()

__all__ = [
    "COLUMN_METADATA_SQL",
    "DEFAULT_ODBC_DRIVER",
    "ODBC_SQL_ATTR_ACCESS_MODE",
    "ODBC_SQL_MODE_READ_ONLY",
    "SQLSERVER",
    "SUPPORTED_DSN_QUERY_KEYS",
    "SqlServerDialect",
    "odbc_connection_string",
    "read_only_connect_attributes",
]
