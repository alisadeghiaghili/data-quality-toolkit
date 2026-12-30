"""The string-hygiene predicates shared by the rule engine and quarantine.

``STRING_LENGTH`` and ``WHITESPACE`` (parity DQT-03) count violations
through one parameterized predicate each, used identically by the grouped
count, the bounded sample and the quarantine move: the counted set, the
sampled set and the moved set are the same rows by construction. The
predicates live here because two modules must ask the same question,
following the ``knowledge.py`` / ``_coded_missing.py`` precedent for
shared fragments.

``STRING_LENGTH``'s length comes from the dialect (``char_length_sql``),
so trailing spaces count honestly on every engine; ``WHITESPACE``'s modes
are a closed set; and every literal the predicates need (the empty string,
the double-space LIKE pattern) is a bound parameter, never SQL text.

Example:
    condition, binds = whitespace_condition('"c"', "blank_only", dialect)
    assert condition == '"c" IS NOT NULL AND TRIM("c") = ?'
    assert binds == ("",)
"""

from __future__ import annotations

from typing import Any

from dqt.exceptions import RuleEvaluationError
from dqt.sql.dialects.base import Dialect

#: The closed set of WHITESPACE modes. A mode outside it is a configuration
# mistake named as one, not a predicate that silently matches nothing.
WHITESPACE_MODES = frozenset({"leading_or_trailing", "blank_only", "internal_double"})


def checked_length_bound(raw: Any, name: str) -> int:
    """Validate one STRING_LENGTH bound.

    Args:
        raw: The value as written in the rule file.
        name: The bound's name, for the error message ("min" or "max").

    Returns:
        The bound as an int.

    Raises:
        RuleEvaluationError: If the value is not an integer >= 0. Booleans
            are refused before the int check, because ``True`` is an int in
            Python and is not a quantity.

    Example:
        assert checked_length_bound(5, "min") == 5
    """
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise RuleEvaluationError(
            f"STRING_LENGTH params.{name} must be an integer >= 0 (or absent), got {raw!r}."
        )
    return raw


def checked_length_bounds(params: dict[str, Any]) -> tuple[int | None, int | None]:
    """Validate a rule's STRING_LENGTH min/max pair.

    Args:
        params: The rule's params dict.

    Returns:
        The ``(min, max)`` pair, either element ``None`` when absent.

    Raises:
        RuleEvaluationError: If neither bound is given, a bound is not an
            integer >= 0, or max is below min (no length can satisfy both).

    Example:
        minimum, maximum = checked_length_bounds({"min": 1, "max": 10})
    """
    minimum = params.get("min")
    maximum = params.get("max")
    if minimum is not None:
        minimum = checked_length_bound(minimum, "min")
    if maximum is not None:
        maximum = checked_length_bound(maximum, "max")
    if minimum is None and maximum is None:
        raise RuleEvaluationError(
            "STRING_LENGTH requires at least one of params.min or params.max."
        )
    if minimum is not None and maximum is not None and maximum < minimum:
        raise RuleEvaluationError(
            f"STRING_LENGTH params.max ({maximum}) is below params.min "
            f"({minimum}): no length can satisfy both."
        )
    return minimum, maximum


def string_length_condition(
    quoted_column: str,
    dialect: Dialect,
    min_val: int | None,
    max_val: int | None,
) -> tuple[str, tuple[Any, ...]]:
    """The predicate selecting non-NULL values outside [min, max].

    Shared by the aggregate fragment, the sample read and the quarantine
    move, so the counted, sampled and moved rows are the same rows by
    construction. NULL is not a violation: it is not applicable, the
    reading the reference rule takes too.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect supplying the length expression and placeholder.
        min_val: Inclusive lower bound, or None.
        max_val: Inclusive upper bound, or None.

    Returns:
        The predicate body (without WHERE) and its bind values.

    Example:
        condition, binds = string_length_condition('"c"', dialect, 1, 10)
    """
    length = dialect.char_length_sql(quoted_column)
    placeholder = dialect.parameter_placeholder
    if min_val is not None and max_val is not None:
        return (
            f"{quoted_column} IS NOT NULL AND "
            f"({length} < {placeholder} OR {length} > {placeholder})",
            (min_val, max_val),
        )
    if min_val is not None:
        return f"{quoted_column} IS NOT NULL AND {length} < {placeholder}", (min_val,)
    return f"{quoted_column} IS NOT NULL AND {length} > {placeholder}", (max_val,)


def whitespace_condition(
    quoted_column: str, dialect: Dialect, mode: Any
) -> tuple[str, tuple[Any, ...]]:
    """The predicate selecting non-NULL values failing *mode*.

    The three closed modes:

    * ``blank_only`` -- the value trims to the empty string (empty or
      whitespace-only).
    * ``leading_or_trailing`` -- trimming changes the value (it carries
      edge whitespace).
    * ``internal_double`` -- the value contains two consecutive spaces.

    Every literal is bound: the empty string and the double-space LIKE
    pattern are parameters, never SQL text.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect supplying the placeholder.
        mode: One of :data:`WHITESPACE_MODES`.

    Returns:
        The predicate body (without WHERE) and its bind values.

    Raises:
        RuleEvaluationError: If the mode is not in the closed set.

    Example:
        condition, binds = whitespace_condition('"c"', "blank_only", dialect)
    """
    if not isinstance(mode, str) or mode not in WHITESPACE_MODES:
        raise RuleEvaluationError(
            f"WHITESPACE params.mode must be one of "
            f"{', '.join(sorted(WHITESPACE_MODES))}, got {mode!r}."
        )
    trimmed = f"TRIM({quoted_column})"
    placeholder = dialect.parameter_placeholder
    if mode == "blank_only":
        return f"{quoted_column} IS NOT NULL AND {trimmed} = {placeholder}", ("",)
    if mode == "leading_or_trailing":
        return f"{quoted_column} IS NOT NULL AND {trimmed} <> {quoted_column}", ()
    return f"{quoted_column} IS NOT NULL AND {quoted_column} LIKE {placeholder}", ("%  %",)


__all__ = [
    "WHITESPACE_MODES",
    "checked_length_bound",
    "checked_length_bounds",
    "string_length_condition",
    "whitespace_condition",
]
