"""The closed operator map and shared predicate for COLUMN_ORDER (DQT-05).

``COLUMN_ORDER`` compares two columns within one row (``start_date <=
end_date``, ``discount <= price``), and the rule engine's count, the
bounded sample, and the quarantine move must name the same rows -- the
same construction lesson REFERENCE taught and STRING_LENGTH/WHITESPACE
followed. The predicate lives here because two modules ask the same
question, following the ``knowledge.py`` / ``_coded_missing.py`` /
``_string_hygiene.py`` precedent for shared fragments.

The operator is a closed map, never free text: a rule file writes one of
the Python-style keys, the SQL operator is the map's value, and a key
outside the map is a configuration error named as one. Identifiers are
quoted by the caller (the engine validates them against the discovered
table; quarantine against the source's columns), so an injection string
is refused before any SQL is built.

Example:
    condition = column_order_condition('"start"', '"end"', "<=")
    assert condition == (
        '("start" IS NOT NULL AND "end" IS NOT NULL '
        'AND NOT ("start" <= "end"))'
    )
"""

from __future__ import annotations

from typing import Any

from dqt.exceptions import RuleEvaluationError

#: The closed operator map. The keys are what a rule file writes; the
#: values are what reaches SQL. ``==``/``!=`` map to ``=``/``<>`` because
#: that is the SQL spelling, and the raw key never travels further than
#: the message that names the rule.
COLUMN_ORDER_OPERATORS: dict[str, str] = {
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "==": "=",
    "!=": "<>",
}


def checked_operator(raw: Any) -> str:
    """Map a rule's ``params.op`` to its SQL operator.

    Args:
        raw: The operator as written in the rule file.

    Returns:
        The SQL operator from :data:`COLUMN_ORDER_OPERATORS`.

    Raises:
        RuleEvaluationError: If the value is not a key of the closed map.
            The raw text is echoed in the refusal, never sent to SQL.

    Example:
        assert checked_operator("==") == "="
    """
    if not isinstance(raw, str) or raw not in COLUMN_ORDER_OPERATORS:
        raise RuleEvaluationError(
            f"COLUMN_ORDER params.op must be one of "
            f"{', '.join(sorted(COLUMN_ORDER_OPERATORS))}, got {raw!r}."
        )
    return COLUMN_ORDER_OPERATORS[raw]


def column_order_condition(quoted_left: str, quoted_right: str, sql_op: str) -> str:
    """The violation predicate, exactly as the contract states it.

    Rows with NULL on either side are not violations: a missing end date
    is a completeness problem, not an ordering one, and the predicate says
    so in SQL rather than in a comment.

    Args:
        quoted_left: The left column reference, already quoted by the
            caller's dialect.
        quoted_right: The right column reference, already quoted.
        sql_op: A value of :data:`COLUMN_ORDER_OPERATORS` (never raw text).

    Returns:
        The predicate body, without the ``WHERE`` keyword.

    Example:
        condition = column_order_condition('"a"', '"b"', "<")
        assert "NOT (" in condition
    """
    return (
        f"({quoted_left} IS NOT NULL AND {quoted_right} IS NOT NULL "
        f"AND NOT ({quoted_left} {sql_op} {quoted_right}))"
    )


__all__ = ["COLUMN_ORDER_OPERATORS", "checked_operator", "column_order_condition"]
