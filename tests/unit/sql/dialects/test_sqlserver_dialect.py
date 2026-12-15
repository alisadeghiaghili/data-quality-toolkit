"""Unit tests for the SQL Server dialect's pure SQL construction and decisions.

**No SQL Server instance and no ``pyodbc`` installation exist here.** Nothing
in this file opens a connection, and nothing in it should be read as evidence
that DQT works against a real SQL Server. What it does prove is that every
decision the dialect makes without a server — bracket quoting, ``TOP (n)``
placement, DSN translation, the read-only attribute set, the refusal to fake
regular expressions, and the introspection query text — is what it claims to
be.

Expected values are hand-derived from Microsoft's T-SQL and ODBC
documentation (bracket delimiters escape only ``]``; ``TOP`` precedes the
select list; ODBC connection strings are ``KEY=value`` pairs separated by
``;``; ``SQL_ATTR_ACCESS_MODE`` is 101 and ``SQL_MODE_READ_ONLY`` is 1), not
by running this code.
"""

from __future__ import annotations

import pytest

from dqt.sql.dialects.base import ReadOnlyEnforcement
from dqt.sql.dialects.sqlserver import (
    COLUMN_METADATA_SQL,
    DEFAULT_ODBC_DRIVER,
    ODBC_SQL_ATTR_ACCESS_MODE,
    ODBC_SQL_MODE_READ_ONLY,
    SQLSERVER,
    odbc_connection_string,
    read_only_connect_attributes,
)


class TestIdentifierQuoting:
    def test_plain_identifier_uses_brackets(self):
        # Brackets, not ANSI double quotes: a double-quoted identifier
        # becomes a string literal when QUOTED_IDENTIFIER is OFF.
        assert SQLSERVER.quote_identifier("orders") == "[orders]"

    def test_only_the_closing_bracket_is_doubled(self):
        # Asymmetric delimiters: only "]" can terminate the identifier.
        assert SQLSERVER.quote_identifier("a]b") == "[a]]b]"

    def test_opening_bracket_is_an_ordinary_character(self):
        assert SQLSERVER.quote_identifier("a[b") == "[a[b]"

    def test_double_quote_is_not_special(self):
        # The ANSI escaping rule the other two dialects use would double
        # this; SQL Server's bracket form must not.
        assert SQLSERVER.quote_identifier('a"b') == '[a"b]'

    def test_injection_payload_stays_inside_the_identifier(self):
        payload = "x]; DROP TABLE users; --"
        assert SQLSERVER.quote_identifier(payload) == "[x]]; DROP TABLE users; --]"


class TestQualifiedIdentifier:
    def test_schema_is_qualified(self):
        assert SQLSERVER.qualified_identifier("dbo", "orders") == "[dbo].[orders]"

    def test_none_schema_is_unqualified(self):
        assert SQLSERVER.qualified_identifier(None, "orders") == "[orders]"

    def test_a_schema_named_main_is_not_suppressed(self):
        # "main" is SQLite's implicit schema, not SQL Server's; SQL Server's
        # default is dbo, and a schema named main would be a real one.
        assert SQLSERVER.qualified_identifier("main", "orders") == "[main].[orders]"


class TestSelectAggregatesSql:
    def test_single_expression(self):
        assert SQLSERVER.select_aggregates_sql("[t]", ["COUNT(*)"]) == "SELECT COUNT(*) FROM [t]"

    def test_where_clause_is_appended(self):
        assert (
            SQLSERVER.select_aggregates_sql("[t]", ["COUNT(*)"], "[c] IS NULL")
            == "SELECT COUNT(*) FROM [t] WHERE [c] IS NULL"
        )

    def test_empty_expressions_is_a_programming_error(self):
        with pytest.raises(ValueError, match="at least one expression"):
            SQLSERVER.select_aggregates_sql("[t]", [])


class TestLimitedSelectSql:
    def test_limit_is_a_prefix_not_a_suffix(self):
        """TOP (n) goes before the select list — the structural difference.

        This is the assertion that justifies a dialect layer rather than a
        table of substituted strings: no amount of suffix substitution turns
        ``LIMIT 5`` into ``TOP (5)`` in the right position.
        """
        assert SQLSERVER.limited_select_sql("[t]", ["*"], limit=5) == "SELECT TOP (5) * FROM [t]"

    def test_limit_with_a_where_clause(self):
        assert (
            SQLSERVER.limited_select_sql("[t]", ["[a]", "[b]"], "[c] IS NULL", 3)
            == "SELECT TOP (3) [a], [b] FROM [t] WHERE [c] IS NULL"
        )

    def test_no_limit_emits_no_top(self):
        assert SQLSERVER.limited_select_sql("[t]", ["*"]) == "SELECT * FROM [t]"

    @pytest.mark.parametrize("bad_limit", [0, -1])
    def test_non_positive_limit_is_rejected(self, bad_limit):
        with pytest.raises(ValueError, match="positive"):
            SQLSERVER.limited_select_sql("[t]", ["*"], limit=bad_limit)


class TestRegexIsRefusedRatherThanFaked:
    def test_regex_predicate_raises(self):
        """SQL Server has no regex operator, and LIKE is not one.

        Mapping a regular expression onto ``LIKE`` would answer a different
        question while looking like it answered this one — the exact
        silent-wrong-answer failure mode DQT exists to avoid. The refusal is
        the specified behaviour, not a gap.
        """
        with pytest.raises(ValueError, match="no regular-expression"):
            SQLSERVER.regex_not_matching_predicate("[email]", "^a")

    def test_refusal_message_names_the_dialect(self):
        with pytest.raises(ValueError) as excinfo:
            SQLSERVER.regex_not_matching_predicate("[email]", "^a")
        assert "SQL Server" in str(excinfo.value)


class TestApproximateDistinct:
    def test_sql_server_offers_approx_count_distinct(self):
        # SQL Server 2019+ ships a HyperLogLog-backed APPROX_COUNT_DISTINCT.
        # This is the only dialect of the three that returns an expression,
        # which is why the protocol returns an optional.
        assert SQLSERVER.approximate_distinct_expression("[c]") == "APPROX_COUNT_DISTINCT([c])"


class TestSupportsDistinct:
    """`NEW-AF`: verified live against SQL Server 2022 -- ``Msg 8117`` on the excluded types.

    ``COUNT(DISTINCT c)`` over ``xml`` raises "Operand data type xml is
    invalid for count operator." on a live instance; the deprecated
    ``text``/``ntext``/``image`` LOB types and ``geography``/``geometry``
    are documented to behave the same way. ``varbinary``/``binary`` are
    deliberately absent from this set -- they cannot be ordered but they can
    be compared for equality.
    """

    @pytest.mark.parametrize(
        "data_type", ["text", "ntext", "image", "xml", "geography", "geometry"]
    )
    def test_types_with_no_equality_operator_do_not_support_distinct(self, data_type):
        assert SQLSERVER.supports_distinct(data_type) is False

    @pytest.mark.parametrize(
        "data_type", ["int", "nvarchar", "varbinary", "binary", "bit", "uniqueidentifier"]
    )
    def test_comparable_types_support_distinct(self, data_type):
        assert SQLSERVER.supports_distinct(data_type) is True


class TestIsTextType:
    """`NEW-AF`: only SQL Server's own character types, matched by whole name."""

    @pytest.mark.parametrize("data_type", ["char", "varchar", "nchar", "nvarchar"])
    def test_character_types_are_text(self, data_type):
        assert SQLSERVER.is_text_type(data_type) is True

    @pytest.mark.parametrize(
        "data_type", ["text", "ntext", "datetime2", "int", "bit", "uniqueidentifier"]
    )
    def test_non_character_types_are_not_text(self, data_type):
        assert SQLSERVER.is_text_type(data_type) is False


class TestMeanExpression:
    """`NEW-AF`: verified live -- bare ``AVG`` over ``int`` truncates and can overflow.

    ``AVG(1, 2)`` over a plain ``int`` column returns ``1``, not ``1.5``,
    and once the sum of an ``int`` column passes the ``int`` range the
    accumulator itself raises ``Msg 8115``. Casting to ``FLOAT`` avoids
    both, and applies uniformly -- the expression does not depend on which
    mean-supporting type it is asked for.
    """

    def test_casts_through_float(self):
        assert SQLSERVER.mean_expression("[n]", "int") == "AVG(CAST([n] AS FLOAT))"

    def test_every_mean_supporting_type_gets_the_same_cast(self):
        assert SQLSERVER.mean_expression("[n]", "money") == SQLSERVER.mean_expression("[n]", "int")


class TestExactTextExpression:
    """`NEW-AF`: verified live -- ``VARBINARY(MAX)`` is byte-exact under the default collation.

    A #temp table holding ``'Tehran'``, ``'tehran'`` and ``'Tehran '`` under
    SQL Server 2022's default collation reports ``COUNT(DISTINCT c)`` as
    ``1`` and ``COUNT(DISTINCT CAST(c AS VARBINARY(MAX)))`` as ``3``.
    """

    def test_casts_to_varbinary_max(self):
        assert SQLSERVER.exact_text_expression("[city]") == "CAST([city] AS VARBINARY(MAX))"


class TestOdbcConnectionString:
    def test_full_dsn_with_credentials_and_port(self):
        assert odbc_connection_string("mssql://sa:pw@localhost:1433/dqt") == (
            f"DRIVER={{{DEFAULT_ODBC_DRIVER}}};"
            "SERVER=localhost,1433;"
            "DATABASE=dqt;"
            "UID=sa;"
            "PWD=pw;"
            "Encrypt=yes;"
            "TrustServerCertificate=no"
        )

    def test_dsn_without_port_omits_the_comma_form(self):
        assert "SERVER=localhost;" in odbc_connection_string("mssql://sa:pw@localhost/dqt")

    def test_dsn_without_credentials_uses_integrated_authentication(self):
        connection_string = odbc_connection_string("mssql://localhost/dqt")
        assert "Trusted_Connection=yes" in connection_string
        assert "UID=" not in connection_string
        assert "PWD=" not in connection_string

    def test_sqlserver_scheme_alias_is_accepted(self):
        assert odbc_connection_string("sqlserver://localhost/dqt").startswith("DRIVER=")

    def test_driver_query_parameter_overrides_the_default(self):
        connection_string = odbc_connection_string(
            "mssql://localhost/dqt?driver=ODBC+Driver+17+for+SQL+Server"
        )
        assert connection_string.startswith("DRIVER={ODBC Driver 17 for SQL Server};")

    def test_encrypt_and_trust_parameters_are_forwarded(self):
        connection_string = odbc_connection_string(
            "mssql://localhost/dqt?encrypt=no&trust_server_certificate=yes"
        )
        assert "Encrypt=no" in connection_string
        assert "TrustServerCertificate=yes" in connection_string

    def test_password_containing_a_url_escape_is_decoded(self):
        # %40 is "@"; the URL parser must decode it rather than splitting on it.
        assert "PWD=p@ss" in odbc_connection_string("mssql://sa:p%40ss@localhost/dqt")

    def test_unknown_query_parameter_is_rejected(self):
        with pytest.raises(ValueError, match="application_intent"):
            odbc_connection_string("mssql://localhost/dqt?application_intent=ReadOnly")

    def test_semicolon_in_a_value_is_rejected(self):
        # A ";" would break out of its ODBC key/value pair.
        with pytest.raises(ValueError, match="must not contain"):
            odbc_connection_string("mssql://sa:a%3Bb@localhost/dqt")

    def test_brace_in_a_value_is_rejected(self):
        with pytest.raises(ValueError, match="must not contain"):
            odbc_connection_string("mssql://localhost/dqt?driver=a%7Bb")

    def test_wrong_scheme_is_rejected(self):
        with pytest.raises(ValueError, match="mssql"):
            odbc_connection_string("postgresql://localhost/dqt")

    def test_missing_database_is_rejected(self):
        with pytest.raises(ValueError, match="database"):
            odbc_connection_string("mssql://localhost")

    def test_missing_host_is_rejected(self):
        with pytest.raises(ValueError, match="host"):
            odbc_connection_string("mssql:///dqt")


class TestReadOnlyAttributes:
    def test_read_only_requests_the_odbc_access_mode_attribute(self):
        assert read_only_connect_attributes(True) == {
            ODBC_SQL_ATTR_ACCESS_MODE: ODBC_SQL_MODE_READ_ONLY
        }

    def test_odbc_constants_match_the_specification(self):
        # ODBC 3.x sqlext.h: SQL_ATTR_ACCESS_MODE = 101, SQL_MODE_READ_ONLY = 1.
        assert (ODBC_SQL_ATTR_ACCESS_MODE, ODBC_SQL_MODE_READ_ONLY) == (101, 1)

    def test_writable_connection_requests_nothing(self):
        assert read_only_connect_attributes(False) == {}

    def test_enforcement_is_advisory_not_driver_enforced(self):
        """SQL Server cannot hold a connection read-only, and DQT says so.

        The ODBC access-mode attribute is a hint the specification permits a
        driver to ignore, and ``ApplicationIntent=ReadOnly`` routes rather
        than forbids. Recording this as ADVISORY is what lets
        ``get_connection`` warn instead of silently implying a guarantee DQT
        does not have on this database.
        """
        assert SQLSERVER.read_only_enforcement is ReadOnlyEnforcement.ADVISORY


class TestIntrospectionSql:
    def test_column_metadata_sql_selects_base_tables_only(self):
        """Views are excluded, because DQT profiles what is stored.

        Asserted as properties rather than as a frozen string: `NEW-M`
        extended this query, and a snapshot test of SQL that is expected to
        grow only ever reports that it grew.
        """
        normalised = " ".join(COLUMN_METADATA_SQL.split())

        assert "WHERE t.TABLE_TYPE = 'BASE TABLE'" in normalised
        assert "NOT IN ('sys', 'INFORMATION_SCHEMA')" in normalised
        assert "ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION" in normalised

    def test_column_metadata_sql_reports_primary_keys(self):
        """`NEW-M` addresses rows by key, so discovery has to find the key."""
        normalised = " ".join(COLUMN_METADATA_SQL.split())

        assert "IS_PRIMARY_KEY" in normalised
        assert "'PRIMARY KEY'" in normalised

    def test_a_table_without_a_primary_key_is_not_dropped_from_discovery(self):
        """The key joins are LEFT JOINs, which is load-bearing.

        Inner joins would hide every keyless table, so DQT would profile a
        database and silently omit tables -- and cleansing could not report
        that a table has no key if it never saw the table.
        """
        normalised = " ".join(COLUMN_METADATA_SQL.split())

        assert "LEFT JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS" in normalised
        assert "LEFT JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE" in normalised


class TestDateGapCapabilities:
    """T-SQL is where the second capability earns its keep: ``DISTINCT``
    must come before ``TOP``, which no shared string suffix composes."""

    def test_only_the_true_date_type_qualifies(self):
        assert SQLSERVER.supports_date_gap("date") is True
        assert SQLSERVER.supports_date_gap("DATE") is True

    def test_the_datetime_family_is_refused_by_name(self):
        for type_name in (
            "datetime",
            "datetime2",
            "smalldatetime",
            "datetimeoffset",
            "timestamp",
            "varchar",
        ):
            assert SQLSERVER.supports_date_gap(type_name) is False, type_name

    def test_bounded_distinct_puts_top_after_distinct(self):
        assert (
            SQLSERVER.bounded_distinct_select_sql("[t]", "[d]", "[d] IS NOT NULL", 5)
            == "SELECT DISTINCT TOP (5) [d] FROM [t] WHERE [d] IS NOT NULL"
        )

    def test_bounded_distinct_without_where(self):
        assert (
            SQLSERVER.bounded_distinct_select_sql("[t]", "[d]", None, 5)
            == "SELECT DISTINCT TOP (5) [d] FROM [t]"
        )

    def test_bounded_distinct_rejects_a_non_positive_limit(self):
        with pytest.raises(ValueError):
            SQLSERVER.bounded_distinct_select_sql("[t]", "[d]", None, 0)
