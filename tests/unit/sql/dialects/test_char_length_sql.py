"""``char_length_sql``: honest character counts on every engine (DQT-03).

``STRING_LENGTH`` needs the character length of a text value, and the
three engines disagree about what that means for trailing spaces:
SQLite's ``LENGTH`` and PostgreSQL's ``CHAR_LENGTH`` count every
character, while T-SQL's ``LEN`` strips trailing spaces -- ``LEN('abc ')``
is 3, not 4. The dialect method compensates where the engine deviates, so
the rule engine never has to know which engine it is on.

Expected values are hand-derived from each engine's documented string
functions, not by running them here: SQLite and PostgreSQL carry the
plain count; SQL Server's compensation (append a character that can never
be a trailing space, subtract the one appended) is arithmetic on ``LEN``'s
documented behaviour. The SQL Server claim is proven live by CI's SQL
Server 2022 job.
"""

from __future__ import annotations

from dqt.sql.dialects import get_dialect_by_name


def test_sqlite_counts_every_character() -> None:
    dialect = get_dialect_by_name("sqlite")

    assert dialect.char_length_sql('"code"') == 'LENGTH("code")'


def test_postgresql_counts_characters() -> None:
    dialect = get_dialect_by_name("postgresql")

    assert dialect.char_length_sql('"code"') == 'CHAR_LENGTH("code")'


def test_sqlserver_compensates_for_len_stripping_trailing_spaces() -> None:
    dialect = get_dialect_by_name("sqlserver")

    # LEN strips trailing spaces; appending a character that can never be
    # a trailing space makes the count honest again: LEN('abc ' + 'x') is
    # 5, minus the 1 appended is 4. N'x' keeps the concatenation in
    # nvarchar space, where Persian characters survive the literal's
    # implicit conversion untouched.
    assert dialect.char_length_sql("[code]") == "LEN([code] + N'x') - 1"
