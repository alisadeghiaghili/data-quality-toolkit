"""Unit tests for the PostgreSQL dialect's pure SQL construction.

No PostgreSQL server or driver exists in this repository's CI or development
environment, so nothing here opens a connection. Every expected string is
hand-written from the SQL ``schema_discovery.py`` and ``rules.py`` emitted for
PostgreSQL before `DQT-08` moved it into this dialect; the connection and
introspection paths remain unexercised and are named as such in
``postgresql.py``'s own module docstring.
"""

from __future__ import annotations

import pytest

from dqt.sql.dialects.base import ReadOnlyEnforcement
from dqt.sql.dialects.postgresql import COLUMN_METADATA_SQL, POSTGRESQL


class TestIdentifierQuoting:
    def test_plain_identifier(self):
        assert POSTGRESQL.quote_identifier("orders") == '"orders"'

    def test_embedded_double_quote_is_doubled(self):
        assert POSTGRESQL.quote_identifier('a"b') == '"a""b"'


class TestQualifiedIdentifier:
    def test_schema_is_always_qualified(self):
        assert POSTGRESQL.qualified_identifier("public", "orders") == '"public"."orders"'

    def test_none_schema_is_unqualified(self):
        assert POSTGRESQL.qualified_identifier(None, "orders") == '"orders"'

    def test_a_schema_literally_named_main_is_not_suppressed(self):
        """PostgreSQL has no implicit "main"; a schema so named is real.

        Before `DQT-08`, the shared ``qualified_identifier`` applied SQLite's
        "main is implicit" rule to every dialect, so a PostgreSQL table in a
        schema named ``main`` was addressed unqualified and silently resolved
        through ``search_path`` to whatever table that found. Ground truth is
        PostgreSQL's own naming rules, not DQT's code: ``main`` there is an
        ordinary schema name.
        """
        assert POSTGRESQL.qualified_identifier("main", "orders") == '"main"."orders"'


class TestSelectAggregatesSql:
    def test_single_expression(self):
        assert POSTGRESQL.select_aggregates_sql('"t"', ["COUNT(*)"]) == 'SELECT COUNT(*) FROM "t"'

    def test_where_clause_is_appended(self):
        assert (
            POSTGRESQL.select_aggregates_sql('"t"', ["COUNT(*)"], '"c" IS NULL')
            == 'SELECT COUNT(*) FROM "t" WHERE "c" IS NULL'
        )

    def test_empty_expressions_is_a_programming_error(self):
        with pytest.raises(ValueError, match="at least one expression"):
            POSTGRESQL.select_aggregates_sql('"t"', [])


class TestLimitedSelectSql:
    def test_limit_is_a_trailing_clause(self):
        assert POSTGRESQL.limited_select_sql('"t"', ["*"], limit=5) == 'SELECT * FROM "t" LIMIT 5'

    @pytest.mark.parametrize("bad_limit", [0, -1])
    def test_non_positive_limit_is_rejected(self, bad_limit):
        with pytest.raises(ValueError, match="positive"):
            POSTGRESQL.limited_select_sql('"t"', ["*"], limit=bad_limit)


class TestRegexPredicate:
    def test_predicate_uses_the_native_operator(self):
        # Byte-for-byte the WHERE body rules._eval_regex built for
        # PostgreSQL before the move, placeholder included.
        assert (
            POSTGRESQL.regex_not_matching_predicate('"email"', "^a")
            == '"email" IS NOT NULL AND NOT ("email" ~ %s)'
        )

    def test_pattern_is_never_interpolated_into_the_sql(self):
        predicate = POSTGRESQL.regex_not_matching_predicate('"email"', "'; DROP TABLE users; --")
        assert "DROP TABLE" not in predicate
        assert predicate.count("%s") == 1

    def test_pattern_is_not_pre_compiled_by_python(self):
        """A pattern Python rejects must still reach the server.

        PostgreSQL uses POSIX regular expressions, not Python's dialect, so
        pre-validating with :mod:`re` would reject patterns the server
        accepts. This asserts the dialect does not do that.
        """
        predicate = POSTGRESQL.regex_not_matching_predicate('"e"', "(unbalanced")

        # Reaching this line is most of the assertion: a dialect that ran the
        # pattern through re.compile would have raised on "(unbalanced".
        assert "%s" in predicate
        # And the pattern travels as a bind parameter, never interpolated --
        # which is both why the server gets to judge it and why a pattern can
        # never carry SQL into the statement.
        assert "unbalanced" not in predicate


class TestApproximateDistinct:
    def test_stock_postgresql_has_no_builtin_approximation(self):
        assert POSTGRESQL.approximate_distinct_expression('"c"') is None


class TestSupportsDistinct:
    """`NEW-AF`: PostgreSQL's json and geometric types have no equality operator.

    Hand-derived from the PostgreSQL manual: ``json`` (unlike ``jsonb``) has
    no default equality operator, and none of the geometric types (point,
    line, lseg, box, path, polygon, circle) do either. Every other type here
    -- including ``jsonb`` and ``bytea``, which do not order -- supports
    ``=`` and so supports a distinct count.
    """

    @pytest.mark.parametrize(
        "data_type", ["json", "point", "line", "lseg", "box", "path", "polygon", "circle"]
    )
    def test_types_with_no_equality_operator_do_not_support_distinct(self, data_type):
        assert POSTGRESQL.supports_distinct(data_type) is False

    @pytest.mark.parametrize(
        "data_type", ["integer", "text", "jsonb", "bytea", "boolean", "uuid", "timestamp"]
    )
    def test_comparable_types_support_distinct(self, data_type):
        assert POSTGRESQL.supports_distinct(data_type) is True


class TestIsTextType:
    """`NEW-AF`: only PostgreSQL's own character types, matched by whole name.

    ``date``, ``timestamp``, ``boolean`` and ``uuid`` are all
    orderable-but-not-numeric, which is precisely the set the old
    ``_is_text_like`` inference misclassified as text -- and then asked for
    ``LOWER(TRIM(...))`` over, which PostgreSQL has no implicit cast to
    support.
    """

    @pytest.mark.parametrize(
        "data_type",
        ["text", "character varying", "varchar", "character", "char", "bpchar", "citext", "name"],
    )
    def test_character_types_are_text(self, data_type):
        assert POSTGRESQL.is_text_type(data_type) is True

    @pytest.mark.parametrize(
        "data_type", ["date", "timestamp", "time", "interval", "boolean", "uuid", "integer"]
    )
    def test_orderable_non_character_types_are_not_text(self, data_type):
        assert POSTGRESQL.is_text_type(data_type) is False


class TestMeanExpression:
    """`NEW-AF`: PostgreSQL has no ``AVG(money)`` at all."""

    def test_money_is_cast_through_numeric(self):
        assert POSTGRESQL.mean_expression('"price"', "money") == 'AVG(CAST("price" AS NUMERIC))'

    def test_every_other_type_averages_directly(self):
        assert POSTGRESQL.mean_expression('"score"', "integer") == 'AVG("score")'
        assert POSTGRESQL.mean_expression('"score"', "numeric") == 'AVG("score")'


class TestExactTextExpression:
    """`NEW-AF`: a byte-comparison collation, regardless of the column's own."""

    def test_casts_to_text_and_forces_c_collation(self):
        assert POSTGRESQL.exact_text_expression('"city"') == 'CAST("city" AS TEXT) COLLATE "C"'


class TestIntrospectionSql:
    def test_column_metadata_sql_reads_the_right_catalog(self):
        """The query still asks information_schema and excludes system schemas.

        This used to assert the text byte-for-byte against the pre-`DQT-08`
        query, which was the right check for a move that was supposed to
        change nothing. `NEW-M` deliberately extended it, so the assertion is
        now on the properties that have to hold rather than on a frozen
        string -- a snapshot test of SQL that is expected to grow only ever
        reports that it grew.
        """
        normalised = " ".join(COLUMN_METADATA_SQL.split())

        assert "information_schema.columns" in normalised
        assert "NOT IN ('information_schema', 'pg_catalog')" in normalised
        assert "ORDER BY c.table_schema, c.table_name, c.ordinal_position" in normalised

    def test_column_metadata_sql_reports_primary_keys(self):
        """`NEW-M` needs to know which columns form the key.

        Cleansing addresses rows by primary key so a stored plan still points
        at the same rows when it is applied later; discovery is where that
        information has to come from.
        """
        normalised = " ".join(COLUMN_METADATA_SQL.split())

        assert "is_primary_key" in normalised
        assert "table_constraints" in normalised
        assert "'PRIMARY KEY'" in normalised

    def test_a_table_without_a_primary_key_is_not_dropped_from_discovery(self):
        """The key join is a LEFT JOIN, and that is load-bearing.

        An inner join would hide every keyless table from discovery. DQT would
        then profile a database and silently omit tables, which is worse than
        the defect it is here to avoid -- and cleansing could not report that
        a table has no key if it never saw the table.
        """
        normalised = " ".join(COLUMN_METADATA_SQL.split())

        assert "LEFT JOIN information_schema.table_constraints" in normalised
        assert "LEFT JOIN information_schema.key_column_usage" in normalised


class TestReadOnlyEnforcementLevel:
    def test_postgresql_read_only_is_driver_enforced(self):
        assert POSTGRESQL.read_only_enforcement is ReadOnlyEnforcement.DRIVER_ENFORCED


class TestDateGapCapabilities:
    """Parity 1.3b: the strict ``date``-only gate, per the settled v1
    semantics — timestamps are refused by name, not truncated."""

    def test_only_the_true_date_type_qualifies(self):
        assert POSTGRESQL.supports_date_gap("date") is True
        assert POSTGRESQL.supports_date_gap("DATE") is True

    def test_timestamps_are_refused_by_name(self):
        for type_name in (
            "timestamp",
            "timestamp without time zone",
            "timestamp with time zone",
            "timestamptz",
        ):
            assert POSTGRESQL.supports_date_gap(type_name) is False, type_name

    def test_everything_else_is_refused(self):
        for type_name in ("varchar", "text", "integer", "boolean", "uuid", "jsonb"):
            assert POSTGRESQL.supports_date_gap(type_name) is False, type_name

    def test_bounded_distinct_statement(self):
        assert (
            POSTGRESQL.bounded_distinct_select_sql('"t"', '"d"', '"d" IS NOT NULL', 5)
            == 'SELECT DISTINCT "d" FROM "t" WHERE "d" IS NOT NULL LIMIT 5'
        )

    def test_bounded_distinct_rejects_a_non_positive_limit(self):
        with pytest.raises(ValueError):
            POSTGRESQL.bounded_distinct_select_sql('"t"', '"d"', None, 0)
