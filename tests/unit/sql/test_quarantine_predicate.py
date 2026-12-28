"""Validation refusals of the quarantine predicate builder.

:func:`dqt.sql.cleansing._quarantine_predicate` turns a rule sub-config into
the FROM suffix, WHERE clause and binds that select a rule's violating rows.
A rule that does not describe a runnable check must be refused by name, at
plan time, before any SQL is built. These are those refusals — the S3776
split gave each expression's compiler its own validation, and this file holds
each one to a named message.

The checks raise before touching the database, so these are plain unit tests:
a malformed rule dict in, a :class:`ValueError` out.
"""

from __future__ import annotations

import pytest

from dqt.sql.cleansing import _quarantine_predicate
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.schema_discovery import DiscoveredColumn, DiscoveredTable


def _source() -> DiscoveredTable:
    """A two-column source table for the predicate tests.

    Returns:
        A DiscoveredTable named ``orders`` with ``email`` and ``amount``.

    Example:
        source = _source()
    """
    return DiscoveredTable(
        schema_name=None,
        table_name="orders",
        columns=[
            DiscoveredColumn(
                schema_name=None,
                table_name="orders",
                column_name="email",
                data_type="VARCHAR(255)",
                nullable=True,
            ),
            DiscoveredColumn(
                schema_name=None,
                table_name="orders",
                column_name="amount",
                data_type="REAL",
                nullable=True,
            ),
        ],
    )


def _predicate(rule: dict[str, object]):
    """Build the predicate for *rule* against the source table.

    Args:
        rule: The rule sub-config to compile.

    Returns:
        The (suffix, where, binds) triple, or raises.

    Example:
        _predicate({"expression": "NOT NULL", "column": "email"})
    """
    return _quarantine_predicate(rule, _source(), "orders", SqliteDialect())


def test_a_rule_without_a_column_is_refused_by_name() -> None:
    """NOT NULL with no column names the missing key, not a driver error."""
    with pytest.raises(ValueError, match=r"requires params\.rule\.column"):
        _predicate({"expression": "NOT NULL"})


def test_a_range_with_a_non_numeric_bound_is_refused() -> None:
    """A string bound is a configuration mistake, named as one."""
    with pytest.raises(ValueError, match="must be a number"):
        _predicate({"expression": "RANGE", "column": "amount", "min": "abc"})


def test_a_range_with_neither_bound_is_refused() -> None:
    """A range with no bounds checks nothing; refuse rather than move nothing."""
    with pytest.raises(ValueError, match="at least one of min / max"):
        _predicate({"expression": "RANGE", "column": "amount"})


def test_a_conditional_without_when_equals_is_refused() -> None:
    """CONDITIONAL_NOT_NULL needs the value that triggers the check."""
    with pytest.raises(ValueError, match="when_equals"):
        _predicate(
            {"expression": "CONDITIONAL_NOT_NULL", "column": "email", "when_column": "email"}
        )


def test_a_regex_without_a_pattern_is_refused() -> None:
    """REGEX with no pattern is refused by name, before the dialect is asked."""
    with pytest.raises(ValueError, match=r"requires params\.rule\.pattern"):
        _predicate({"expression": "REGEX", "column": "email"})
