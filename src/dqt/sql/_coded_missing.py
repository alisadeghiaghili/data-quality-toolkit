"""The coded-missing predicate shared by the rule engine and quarantine.

A NULL is the obvious missing value; production tables also carry coded
ones -- ``""``, ``"N/A"``, ``"نامشخص"``, ``-99`` -- that a plain
``IS NULL`` predicate waves through. ``params.sentinels`` (parity task
DQT-02) extends a ``NOT NULL`` rule's missing-value predicate with those
codes, and the extension lives here because three call sites must ask
the *same* question: the grouped count in :mod:`dqt.sql.rules`, the
bounded sample in the same module, and the quarantine move in
:mod:`dqt.sql.cleansing`. The counted set, the sampled set and the moved
set are the same rows by construction -- one predicate, bound values,
three answers.

The values are validated, not trusted: a sentinel list is a list or
tuple of at most :data:`MAX_SENTINELS` uniform scalars -- all strings, or
all finite numbers. Booleans, ``None``, NaN, infinity, empty and mixed
lists are refused loudly, because a sentinel list that says nothing is
worse than no sentinel list: it reads like a policy and computes like a
typo.

Example:
    predicate, binds = coded_missing_predicate('"status"', ("N/A",), dialect)
    assert predicate == '("status" IS NULL OR "status" IN (?))'
    assert binds == ("N/A",)
"""

from __future__ import annotations

import math
from typing import Any

from dqt.exceptions import RuleEvaluationError
from dqt.sql.dialects.base import Dialect

#: The most coded-missing values one rule may name. A longer list is a
#: different kind of mistake: the codes belong in a lookup table behind
#: the REFERENCE rule, not in an IN clause.
MAX_SENTINELS = 64


def checked_sentinels(raw: Any) -> tuple[Any, ...]:
    """Validate a ``params.sentinels`` value into a bind-ready tuple.

    Args:
        raw: The value as written in the rule file.

    Returns:
        The sentinels as a tuple, in the rule's own order.

    Raises:
        RuleEvaluationError: If the value is not a non-empty list or tuple
            of at most :data:`MAX_SENTINELS` uniform scalars -- all
            strings, or all finite numbers. Booleans, ``None``, NaN and
            infinity are refused by name: ``True`` is neither a quantity
            nor a code, and a comparison against NaN or infinity matches
            nothing (or everything, on an engine whose affinity disagrees)
            -- never what a sentinel list means.

    Example:
        sentinels = checked_sentinels(["N/A", "نامشخص"])
        assert sentinels == ("N/A", "نامشخص")
    """
    if not isinstance(raw, list | tuple):
        raise RuleEvaluationError(
            "params.sentinels must be a list or tuple of scalar values, got "
            f"{type(raw).__name__}: {raw!r}. A single string is not a list "
            'of codes -- wrap it: ["N/A"].'
        )
    if not raw:
        raise RuleEvaluationError(
            "params.sentinels must be non-empty: a sentinel list with no "
            "values extends the missing-value predicate with nothing, which "
            "reads like a policy and computes like a typo."
        )
    if len(raw) > MAX_SENTINELS:
        raise RuleEvaluationError(
            f"params.sentinels accepts at most {MAX_SENTINELS} values, got "
            f"{len(raw)}. A longer code list is a reference set: put it in "
            "a lookup table and use REFERENCE."
        )
    kinds: set[str] = set()
    for value in raw:
        if isinstance(value, bool):
            raise RuleEvaluationError(
                f"params.sentinels rejects the boolean {value!r}: True is "
                "neither a quantity nor a code."
            )
        if isinstance(value, str):
            kinds.add("str")
        elif isinstance(value, int | float):
            # Python ints are always finite -- whatever their magnitude --
            # so only floats need the check, and asking isfinite() about a
            # 10**400 would overflow the conversion instead of answering.
            if isinstance(value, float) and not math.isfinite(value):
                raise RuleEvaluationError(
                    f"params.sentinels rejects {value!r}: NaN and infinity are not codes."
                )
            kinds.add("num")
        else:
            raise RuleEvaluationError(
                f"params.sentinels rejects {value!r} "
                f"({type(value).__name__}): sentinels are strings or finite "
                "numbers."
            )
    if len(kinds) > 1:
        raise RuleEvaluationError(
            "params.sentinels must be uniform -- all strings or all finite "
            "numbers, not both: the column's own affinity governs the "
            "comparison, and a mixed list compares against neither kind "
            "honestly."
        )
    return tuple(raw)


def coded_missing_predicate(
    quoted_column: str, sentinels: tuple[Any, ...], dialect: Dialect
) -> tuple[str, tuple[Any, ...]]:
    """The shared missing-value predicate for a NOT NULL check.

    Without sentinels this is the plain ``IS NULL`` predicate with no
    binds -- byte-identical to the SQL DQT compiled before sentinels
    existed. With them, the NULL test and the coded test ride in one
    parameterized predicate, so the count, the sample and the quarantine
    move cannot disagree about which rows violate.

    Args:
        quoted_column: The column reference, already quoted by the
            caller's dialect.
        sentinels: The validated coded-missing values (see
            :func:`checked_sentinels`); empty means "NULLs only".
        dialect: Dialect supplying the placeholder syntax.

    Returns:
        The predicate body (without ``WHERE``) and the bind values in
        placeholder order.

    Example:
        predicate, binds = coded_missing_predicate('"status"', (), dialect)
        assert predicate == '"status" IS NULL'
        assert binds == ()
    """
    if not sentinels:
        return f"{quoted_column} IS NULL", ()
    placeholders = ", ".join(dialect.parameter_placeholder for _ in sentinels)
    return (
        f"({quoted_column} IS NULL OR {quoted_column} IN ({placeholders}))",
        tuple(sentinels),
    )


__all__ = ["MAX_SENTINELS", "checked_sentinels", "coded_missing_predicate"]
