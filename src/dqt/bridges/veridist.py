"""Adapter for the `veridist` sibling package (parity DQT-15).

This is the only module in DQT permitted to know `veridist` exists, and it
imports it lazily so that ``import dqt`` keeps working on a machine that does
not have it. `veridist` fits probability distributions to observations by
maximum likelihood; DQT operates on databases, so the adapter's job is to read
a *bounded numeric sample* out of SQL, translate each row into the observation
veridist expects (exact, or right-censored when a status column marks it), and
translate the fit back into a plain dict the report can render.

The fit is a distribution description, not a quality verdict: DQT reports what
`veridist` measured about a column's shape and leaves the judgement to the
reader. A fit that does not converge is recorded as a note, never raised --
a bridge that crashes because a third-party optimiser did is a bridge that
failed its own contract.

**Right-censoring convention.** ``status_column`` is read as an *event
observed* flag: a truthy status is an exact observation
(``ExactLifetime`` / ``ExactValue``), and a falsy one (``0``, ``NULL``, empty)
is right-censored at the recorded value (``RightCensoredLifetime`` /
``RightCensoredValue``). A column with the opposite encoding should invert it
(e.g. ``NOT is_censored``) before profiling. A row whose *value* is NULL is
skipped and counted, never censored: a missing measurement is not a bound.

**Family.** The default ``"lognormal"`` suits positive, right-skewed, often
censored columns (durations, amounts). Lifetime families (``lognormal``,
``weibull_min``, ``exponential``, ``gamma``) take lifetime observations; the
value families (``normal``, ``gumbel_right``) take value observations. The
adapter picks the observation class from the family, so the caller names one
string and the right pair is built.

Example:
    from dqt.bridges.veridist import (
        attach_veridist_result, run_veridist, sample_numeric_column,
    )

    sample = sample_numeric_column(config, "orders", "amount", status_column="churned")
    analysis = run_veridist(sample, table_name="orders", column_name="amount")
    attach_veridist_result(result, analysis)
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from typing import Any

from dqt.common.models import ConnectionConfig, PipelineResult
from dqt.sql._connect import get_connection, get_dialect_for

#: The largest sample the bridge will read for one column. Bounded like every
#: other evidence read: a fit does not need a million rows, and an unbounded
#: one is a memory surprise on a large table.
DEFAULT_SAMPLE_LIMIT = 10_000

#: Families whose observations are ``ExactValue`` / ``RightCensoredValue``.
#: Every other supported family is a lifetime family and takes
#: ``ExactLifetime`` / ``RightCensoredLifetime``.
_VALUE_FAMILIES = frozenset({"normal", "gumbel_right"})


def _import_optional(module_name: str) -> Any:
    """Import an optional dependency, or explain how to install it.

    Args:
        module_name: Module to import, e.g. ``"veridist"``.

    Returns:
        The imported module.

    Raises:
        ImportError: If it is not installed, naming the extra that provides it.

    Example:
        veridist = _import_optional("veridist")
    """
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise ImportError(
            f"{module_name} is required for the veridist bridge but is not installed. "
            f"Install it with: pip install 'dqt[bridges]'. DQT core does not need it -- "
            "only this bridge does, and only when called."
        ) from exc


def _is_censored(status: Any) -> bool:
    """Report whether a status value marks the row right-censored.

    The status column is an *event observed* flag: falsy (``0``, ``None``,
    empty string, ``False``) means the event was not observed, so the value is
    a right-censoring bound; truthy means it was observed exactly.

    Args:
        status: The status column's value for one row.

    Returns:
        True when the row is right-censored.

    Example:
        assert _is_censored(0) is True
        assert _is_censored(1) is False
    """
    return not status


def sample_numeric_column(
    connection_config: ConnectionConfig,
    table_name: str,
    column_name: str,
    *,
    schema_name: str | None = None,
    status_column: str | None = None,
    limit: int = DEFAULT_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """Read one numeric column -- and an optional status column -- as a sample.

    Both identifiers are quoted through the live dialect (never interpolated),
    and the read is bounded by *limit* using the dialect's own limit syntax.
    A row whose value is NULL is skipped and counted in ``null_count``; a NULL
    value is not a bound and is never censored.

    Args:
        connection_config: Connection to read from.
        table_name: Table holding the column.
        column_name: The numeric column to sample.
        schema_name: Schema of *table_name*, or None.
        status_column: Optional column marking each row's censoring status
            (see the module docstring for the convention).
        limit: Maximum rows to read.

    Returns:
        A dict with ``values`` (the non-NULL numbers, in read order),
        ``censored`` (a parallel list of bools), ``null_count`` (rows skipped
        for a NULL value) and ``sampled_rows`` (rows read).

    Example:
        sample = sample_numeric_column(config, "orders", "amount")
    """
    dialect = get_dialect_for(connection_config)
    qualified = dialect.qualified_identifier(schema_name, table_name)
    expressions = [dialect.quote_identifier(column_name)]
    if status_column:
        expressions.append(dialect.quote_identifier(status_column))
    sql = dialect.limited_select_sql(qualified, expressions, limit=limit)

    connection = get_connection(connection_config)
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        rows = cursor.fetchall()
    finally:
        connection.close()

    values: list[float] = []
    censored: list[bool] = []
    null_count = 0
    for row in rows:
        cells = list(row)
        raw = cells[0]
        if raw is None:
            null_count += 1
            continue
        values.append(float(raw))
        if status_column:
            censored.append(_is_censored(cells[1] if len(cells) > 1 else None))
        else:
            censored.append(False)
    return {
        "values": values,
        "censored": censored,
        "null_count": null_count,
        "sampled_rows": len(rows),
    }


def _observation_classes(veridist: Any, family: str) -> tuple[Any, Any]:
    """Return the ``(exact, censored)`` observation classes for *family*.

    Args:
        veridist: The imported veridist module.
        family: The distribution family name.

    Returns:
        The pair of observation constructors this family's fit accepts.

    Example:
        exact, censored = _observation_classes(veridist, "lognormal")
    """
    if family in _VALUE_FAMILIES:
        return veridist.ExactValue, veridist.RightCensoredValue
    return veridist.ExactLifetime, veridist.RightCensoredLifetime


def run_veridist(
    sample: dict[str, Any],
    *,
    table_name: str,
    column_name: str,
    schema_name: str | None = None,
    status_column: str | None = None,
    family: str = "lognormal",
) -> dict[str, Any]:
    """Fit *family* to *sample* with `veridist` and translate the result.

    The sample comes from :func:`sample_numeric_column`. Each non-censored
    value becomes an exact observation and each censored one a right-censored
    observation of the family's kind; ``veridist.fit`` is called with the
    family and the observations positionally (its signature is positional-only
    for both). A ``FitSuccess`` is translated to its family, fitted parameters,
    log-likelihood and counts; a ``FitFailure`` is recorded as a note with its
    code rather than raised.

    Args:
        sample: A :func:`sample_numeric_column` result.
        table_name: The column's table.
        column_name: The column's name.
        schema_name: Schema of *table_name*, or None.
        status_column: The status column the sample was read with, recorded
            for the report.
        family: The distribution family; defaults to ``"lognormal"``.

    Returns:
        A plain dict the report renders under ``external_analyses["veridist"]``.

    Raises:
        ImportError: If `veridist` is not installed.

    Example:
        analysis = run_veridist(sample, table_name="orders", column_name="amount")
    """
    veridist = _import_optional("veridist")
    values: Sequence[float] = sample["values"]
    censored: Sequence[bool] = sample["censored"]

    exact_cls, censored_cls = _observation_classes(veridist, family)
    # Lifetime families take ``time=``, value families take ``value=``.
    keyword = "value" if family in _VALUE_FAMILIES else "time"
    observations = [
        (censored_cls if flag else exact_cls)(**{keyword: v})
        for v, flag in zip(values, censored, strict=True)
    ]

    outcome = veridist.fit(family, observations)

    analysis: dict[str, Any] = {
        "analyzer": "veridist",
        "schema_name": schema_name,
        "table_name": table_name,
        "column_name": column_name,
        "status_column": status_column,
        "family": family,
        "sampled_rows": int(sample["sampled_rows"]),
        "null_count": int(sample["null_count"]),
        "event_count": int(outcome.event_count),
        "censored_count": int(outcome.censored_count),
        "fit_succeeded": False,
        "converged": False,
        "parameters": {},
        "log_likelihood": None,
        "notes": [],
    }

    if hasattr(outcome, "converged"):
        # A FitSuccess: it carries the fitted parameters and the counts.
        analysis["fit_succeeded"] = True
        analysis["converged"] = bool(outcome.converged)
        analysis["parameters"] = {str(k): float(v) for k, v in outcome.parameters.items()}
        analysis["log_likelihood"] = float(outcome.log_likelihood)
    else:
        # A FitFailure: record its code as a note, never raise.
        analysis["notes"].append(
            f"veridist fit did not succeed: {getattr(outcome, 'code', outcome)}"
        )
    return analysis


def _qualified_column(schema_name: str | None, table_name: str, column_name: str) -> str:
    """Return the ``schema.table.column`` key a veridist result is stored under.

    Args:
        schema_name: Schema, or None.
        table_name: Table.
        column_name: Column.

    Returns:
        The qualified column key.

    Example:
        assert _qualified_column("main", "orders", "amount") == "main.orders.amount"
    """
    if schema_name is None:
        return f"{table_name}.{column_name}"
    return f"{schema_name}.{table_name}.{column_name}"


def attach_veridist_result(result: PipelineResult, analysis: dict[str, Any]) -> None:
    """Store *analysis* on *result* under its veridist and column key.

    Args:
        result: Pipeline result to attach to.
        analysis: A :func:`run_veridist` result.

    Returns:
        None. *result* is modified in place.

    Example:
        attach_veridist_result(result, analysis)
    """
    key = _qualified_column(
        analysis["schema_name"], analysis["table_name"], analysis["column_name"]
    )
    result.external_analyses.setdefault("veridist", {})[key] = analysis


class VeridistBridge:
    """`veridist` behind a deliberate-call shape, mirroring the other bridges.

    Attributes:
        name: Always ``"veridist"``.

    Example:
        analysis = VeridistBridge().fit(sample, table_name="t", column_name="c")
    """

    name = "veridist"

    def fit(
        self,
        sample: dict[str, Any],
        *,
        table_name: str,
        column_name: str,
        schema_name: str | None = None,
        status_column: str | None = None,
        family: str = "lognormal",
    ) -> dict[str, Any]:
        """Fit a distribution to a sampled column.

        Args:
            sample: A :func:`sample_numeric_column` result.
            table_name: The column's table.
            column_name: The column's name.
            schema_name: Schema of *table_name*, or None.
            status_column: The status column, for the record.
            family: The distribution family.

        Returns:
            A :func:`run_veridist` analysis dict.

        Example:
            analysis = VeridistBridge().fit(sample, table_name="t", column_name="c")
        """
        return run_veridist(
            sample,
            table_name=table_name,
            column_name=column_name,
            schema_name=schema_name,
            status_column=status_column,
            family=family,
        )


__all__ = [
    "DEFAULT_SAMPLE_LIMIT",
    "VeridistBridge",
    "attach_veridist_result",
    "run_veridist",
    "sample_numeric_column",
]
