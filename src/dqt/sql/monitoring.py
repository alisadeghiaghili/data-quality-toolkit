"""
Monitoring for DQT: how each metric moved since the last run.

DQT records the change without being told anything, and calls it a problem
only when told how far is too far. A completeness score that swings ten
points a day is alarming on a customer table and normal on a staging table
that is truncated and reloaded, and nothing in the number distinguishes
them -- the same reasoning :class:`~dqt.common.models.TimelinessConfig`
rests on.

Monitoring here means **data**-quality metrics over time. Service health,
latency and wait statistics are permanent non-goals; see `AGENTS.md`.

Two properties are load-bearing and easy to get wrong:

* **A first observation has no drift, rather than zero drift.** Zero would
  put a flat line on the left edge of every trend and make a column first
  seen today indistinguishable from one stable for a year.
* **Only falls are reported.** A tolerance on the absolute change is the
  natural implementation and alerts whenever the data gets *cleaner*.

:func:`compare_runs` is the two-run end of the same idea: not a tolerance
over time, but a question asked of two stored runs -- what changed between
them. It reads the store, never the live database.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dqt.common.models import DQIssue, DQMetric, MonitoringConfig
from dqt.common.storage import RunStore


def monitor(metrics: list[DQMetric], store: Any = None) -> list[DQMetric]:
    """Annotate each metric with how far it moved since the last run.

    Called without a *store* this returns its input unchanged, which is what
    it did before `F8` and keeps every existing caller working.

    Args:
        metrics: The run's metrics, modified in place and returned.
        store: A :class:`~dqt.common.storage.RunStore` to read history from,
            or None to skip the comparison entirely.

    Returns:
        A new list holding the same metric objects, annotated with
        ``previous_score`` and ``delta`` where a prior observation exists.
        The metrics are annotated in place, so a caller that ignores the
        return value still sees the change; the list itself is a copy so
        the return value says what it did instead of being the caller's
        own object handed back (Sonar S3516).

    Example:
        annotated = monitor(metrics, store=store)
    """
    if store is None:
        return list(metrics)

    for metric in metrics:
        if metric.score is None:
            continue
        history = store.load_metric_history(
            schema_name=metric.schema_name,
            table_name=metric.table_name,
            column_name=metric.column_name,
            dimension=metric.dimension,
            metric_name=metric.metric_name,
            limit=1,
        )
        # Monitoring runs *before* persistence, so the newest stored row is
        # the previous run rather than this one. That ordering is deliberate:
        # it is what lets the deltas themselves be stored, so the history
        # carries them and a chart does not have to recompute them. A metric
        # seen for the first time has no stored row at all.
        if not history:
            continue

        previous = float(history[0]["score"])
        metric.metadata = dict(metric.metadata or {})
        metric.metadata["previous_score"] = previous
        metric.metadata["delta"] = round(metric.score - previous, 10)

    return list(metrics)


def drift_issues(
    metrics: list[DQMetric], config: MonitoringConfig | None, run_id: str
) -> list[DQIssue]:
    """Report metrics that fell further than the configured tolerance.

    Pure over the annotations :func:`monitor` added, so the judgement is
    testable without a store.

    Args:
        metrics: Metrics already annotated by :func:`monitor`.
        config: The tolerance, or None to judge nothing.
        run_id: The current run.

    Returns:
        One issue per metric that fell too far. Empty when *config* is None.

    Example:
        issues = drift_issues(metrics, config, run_id="run-001")
    """
    if config is None:
        return []

    issues: list[DQIssue] = []
    for metric in metrics:
        # Dimension scores only. The tolerance is a fall in a score, which
        # lives in [0, 1]; a row count falling by 400 is not comparable to
        # that, and pretending it is would make one tolerance govern two
        # incomparable scales. Measurements still carry their delta -- the
        # number is recorded, only the verdict is withheld.
        if metric.dimension is None:
            continue
        delta = (metric.metadata or {}).get("delta")
        # Only falls. Getting better is not a problem to report, and a
        # tolerance on the absolute change would alert on exactly that.
        if not isinstance(delta, int | float) or delta >= 0:
            continue
        if -delta <= config.max_score_drop:
            continue

        subject = metric.dimension or metric.metric_name or "metric"
        where = ".".join(part for part in (metric.table_name, metric.column_name) if part)
        issues.append(
            DQIssue(
                issue_id=f"{run_id}:{where or 'run'}:{subject}:drift",
                run_id=run_id,
                dimension=metric.dimension,
                severity="warning",
                message=(
                    f"Drift: {subject} on '{where or 'this run'}' fell "
                    f"{-delta:.3f} since the previous run, past the "
                    f"{config.max_score_drop} tolerance "
                    f"({metric.metadata['previous_score']:.3f} -> {metric.score:.3f})."
                ),
                evidence={
                    "previous_score": metric.metadata["previous_score"],
                    "score": metric.score,
                    "delta": delta,
                },
                schema_name=metric.schema_name,
                table_name=metric.table_name,
                column_name=metric.column_name,
            )
        )
    return issues


def threshold_issues(
    metrics: list[DQMetric],
    thresholds: dict[str, float] | None,
    run_id: str,
) -> list[DQIssue]:
    """Report run-level dimension scores that fell below their configured floor.

    ``metric_thresholds`` states the minimum acceptable score per dimension --
    the point below which a run does not meet its own declared standard.  This
    judges the run-level rollup (``scope == "run"``, emitted by
    :func:`~dqt.sql.metrics.roll_up_dimension_scores`) against those floors, so
    the verdict is about the run as a whole rather than any one table.  Pure
    over the metrics, like :func:`drift_issues`, so it is testable without a
    store or a database.

    Severity is ``"error"``: falling below a floor the operator explicitly set
    is a gate failure, not the statistical wobble :func:`drift_issues` reports
    as a ``"warning"``.  A dimension with no measured score is absent, not
    failing, so it never alerts.

    Args:
        metrics: The run's metrics, including the rollups.
        thresholds: Minimum acceptable score per dimension, or None/empty to
            judge nothing.
        run_id: The current run.

    Returns:
        One issue per dimension whose run-level score fell below its floor, in
        metric order.  Empty when *thresholds* is None or empty, or nothing
        breached.

    Example:
        issues = threshold_issues(metrics, {"completeness": 0.95}, "run-001")
    """
    if not thresholds:
        return []

    issues: list[DQIssue] = []
    for metric in metrics:
        if metric.dimension is None:
            continue
        if (metric.metadata or {}).get("scope") != "run":
            continue
        threshold = thresholds.get(metric.dimension)
        if threshold is None or metric.score >= threshold:
            continue
        issues.append(
            DQIssue(
                issue_id=f"{run_id}:{metric.dimension}:threshold",
                run_id=run_id,
                dimension=metric.dimension,
                severity="error",
                message=(
                    f"{metric.dimension} score {metric.score:.3f} is below the "
                    f"configured minimum of {threshold:.3f}."
                ),
                evidence={"score": metric.score, "threshold": threshold},
            )
        )
    return issues


#: Issue identity across runs: what the issue *is*, never which run raised it.
#: A per-run issue id (it embeds the run id) would make every stored issue
#: "new" against every other run, which is the opposite of a diff.
def _issue_key(row: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Return the cross-run identity of one stored issue row.

    Args:
        row: A row from :meth:`~dqt.common.storage.RunStore.load_issues`.

    Returns:
        ``(rule_name, schema, table, column, dimension)`` with ``None`` parts
        as empty strings. A severity change on the same key is neither new nor
        resolved -- the issue persisted, at a different loudness.

    Example:
        key = _issue_key({"rule_name": "r", "schema_name": None,
                          "table_name": "t", "column_name": None,
                          "dimension": "validity"})
    """
    return (
        row["rule_name"] or "",
        row["schema_name"] or "",
        row["table_name"] or "",
        row["column_name"] or "",
        row["dimension"] or "",
    )


def _index_run(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, int], dict[tuple[str, str, str], dict[str, Any]]]:
    """Split one run's metric rows into a table inventory and column stats.

    Args:
        rows: Rows from :meth:`~dqt.common.storage.RunStore.load_metrics`.

    Returns:
        ``(tables, columns)`` where *tables* maps ``"schema.table"`` to its
        row count (from the ``row_count`` measurement) and *columns* maps
        ``(schema, table, column)`` to the row carrying that column's
        completeness metric and its statistics metadata.

    Example:
        tables, columns = _index_run(store.load_metrics("run-001"))
    """
    tables: dict[str, int] = {}
    columns: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        schema = row["schema_name"] or ""
        table = row["table_name"] or ""
        if row["metric_name"] == "row_count" and table:
            tables[f"{schema}.{table}"] = int(row["value"] or 0)
        elif row["dimension"] == "completeness" and row["column_name"]:
            columns[(schema, table, row["column_name"])] = row
    return tables, columns


def _int_delta(base: Any, target: Any) -> int | None:
    """Return *target* minus *base* when both are integers, else None.

    Args:
        base: The base run's value, from metric metadata.
        target: The target run's value.

    Returns:
        The difference, or ``None`` when either side does not carry an
        integer -- a declined distinct count is absent, not zero, and
        pretending otherwise would report a delta that was never measured.

    Example:
        assert _int_delta(10, 60) == 50
        assert _int_delta(None, 60) is None
    """
    if isinstance(base, int) and not isinstance(base, bool) and isinstance(target, int):
        return target - base
    return None


@dataclass(slots=True)
class ColumnDelta:
    """What changed on one column between two runs.

    Only columns whose measurements moved appear in a :class:`RunDiff`; an
    unchanged column is reported nowhere, because a diff that lists every
    column is a table, not a diff.

    Attributes:
        schema_name: The column's schema.
        table_name: The column's table.
        column_name: The column's name.
        score_delta: Completeness score, target minus base, rounded to ten
            decimals like :func:`monitor`'s deltas; ``None`` when either run
            recorded no score.
        null_count_delta: Null count, target minus base; ``None`` when
            either side lacks the count.
        distinct_count_delta: Distinct count, target minus base; ``None``
            when either side declined distinct counting -- absent, not zero.
        min_value_base: The base run's minimum, as stored (a number, a
            string, or ``None``).
        min_value_target: The target run's minimum. A min/max *delta* is not
            always a number -- text and dates order but do not subtract --
            so both values are carried and the renderer shows the movement.
        max_value_base: The base run's maximum.
        max_value_target: The target run's maximum.

    Example:
        delta = ColumnDelta(
            schema_name="main",
            table_name="t",
            column_name="c",
            score_delta=-0.5,
            null_count_delta=60,
            distinct_count_delta=-40,
            min_value_base=1,
            min_value_target=1,
            max_value_base=100,
            max_value_target=100,
        )
    """

    schema_name: str
    table_name: str
    column_name: str
    score_delta: float | None
    null_count_delta: int | None
    distinct_count_delta: int | None
    min_value_base: Any
    min_value_target: Any
    max_value_base: Any
    max_value_target: Any


def _column_delta(
    schema: str, table: str, column: str, base_row: dict[str, Any], target_row: dict[str, Any]
) -> ColumnDelta | None:
    """Build one column's delta row, or None when nothing changed.

    Args:
        schema: The column's schema.
        table: The column's table.
        column: The column's name.
        base_row: The base run's completeness metric row.
        target_row: The target run's completeness metric row.

    Returns:
        A :class:`ColumnDelta` when any measured quantity moved, else
        ``None``. A quantity absent from either side (a declined distinct
        count, a meanless type) contributes no delta rather than a zero.

    Example:
        delta = _column_delta("main", "t", "c", base_row, target_row)
    """
    base_meta = base_row["metadata"] or {}
    target_meta = target_row["metadata"] or {}
    score_delta = (
        round(float(target_row["score"]) - float(base_row["score"]), 10)
        if base_row["score"] is not None and target_row["score"] is not None
        else None
    )
    null_delta = _int_delta(base_meta.get("null_count"), target_meta.get("null_count"))
    distinct_delta = _int_delta(base_meta.get("distinct_count"), target_meta.get("distinct_count"))
    min_base = base_meta.get("min_value")
    min_target = target_meta.get("min_value")
    max_base = base_meta.get("max_value")
    max_target = target_meta.get("max_value")

    changed = (
        (score_delta is not None and score_delta != 0)
        or (null_delta is not None and null_delta != 0)
        or (distinct_delta is not None and distinct_delta != 0)
        or min_base != min_target
        or max_base != max_target
    )
    if not changed:
        return None
    return ColumnDelta(
        schema_name=schema,
        table_name=table,
        column_name=column,
        score_delta=score_delta,
        null_count_delta=null_delta,
        distinct_count_delta=distinct_delta,
        min_value_base=min_base,
        min_value_target=min_target,
        max_value_base=max_base,
        max_value_target=max_target,
    )


def _issue_rows(store: RunStore, run_id: str) -> list[dict[str, Any]]:
    """Return one run's issue rows in a deterministic order.

    Args:
        store: The store holding the run.
        run_id: The run whose issues to load.

    Returns:
        Issue rows sorted by table, column, rule and severity, so a diff of
        the same two runs reads the same every time.

    Example:
        rows = _issue_rows(store, "run-001")
    """
    return sorted(
        store.load_issues(run_id),
        key=lambda row: (
            row["table_name"] or "",
            row["column_name"] or "",
            row["rule_name"] or "",
            row["severity"] or "",
        ),
    )


@dataclass(slots=True)
class RunDiff:
    """Everything that changed between two stored runs.

    Attributes:
        base_run_id: The older run's id.
        target_run_id: The newer run's id.
        tables_added: ``"schema.table"`` keys present in the target and not
            the base, sorted.
        tables_removed: The mirror image: profiled in the base, gone in the
            target.
        row_count_deltas: ``"schema.table"`` to target minus base row count,
            for tables present in both runs whose row count moved, in sorted
            key order. A table whose count is unchanged is reported nowhere,
            like an unchanged column.
        columns_added: ``"schema.table.column"`` keys in the target only.
        columns_removed: The mirror image.
        column_deltas: One :class:`ColumnDelta` per column whose
            measurements changed, in ``(schema, table, column)`` order.
        new_issues: Stored issue rows the target raised and the base did
            not, keyed by :func:`_issue_key`.
        resolved_issues: The mirror image: the base raised them, the target
            does not.

    Example:
        diff = compare_runs(store, "run-2026-12-29", "run-2026-12-30")
    """

    base_run_id: str
    target_run_id: str
    tables_added: list[str]
    tables_removed: list[str]
    row_count_deltas: dict[str, int]
    columns_added: list[str]
    columns_removed: list[str]
    column_deltas: list[ColumnDelta]
    new_issues: list[dict[str, Any]]
    resolved_issues: list[dict[str, Any]]


def compare_runs(store: RunStore, base_run_id: str, target_run_id: str) -> RunDiff:
    """Diff two stored runs: schema, row counts, column stats, issues.

    Reads the run store only -- never the live database -- so it works
    after the fact and costs one metrics load and one issues load per run.
    A run that was never stored is refused by name: diffing against nothing
    would report "everything changed", which is a different claim from
    "this run is not here".

    Column deltas cover the completeness metric's statistics -- score,
    null count, distinct count, min and max -- and only for columns whose
    measurements moved; row-count deltas are likewise only for tables whose
    count moved. Table-scope rollups and severity-only issue changes
    are outside this v1 diff; the issue identity is
    ``(rule, schema, table, column, dimension)``, never the per-run id.

    Args:
        store: The :class:`~dqt.common.storage.RunStore` holding both runs.
        base_run_id: The run to diff *from*.
        target_run_id: The run to diff *to*.

    Returns:
        A :class:`RunDiff` with deterministic ordering throughout.

    Raises:
        ValueError: If either run is not in the store.

    Example::

        diff = compare_runs(RunStore("dqt_runs.db"), "run-001", "run-002")
    """
    for role, run_id in (("base", base_run_id), ("target", target_run_id)):
        if store.load_run(run_id) is None:
            raise ValueError(
                f"The {role} run {run_id!r} is not in the store; "
                "compare two runs that have been stored."
            )

    base_tables, base_columns = _index_run(store.load_metrics(base_run_id))
    target_tables, target_columns = _index_run(store.load_metrics(target_run_id))

    common_tables = base_tables.keys() & target_tables.keys()
    common_columns = base_columns.keys() & target_columns.keys()

    column_deltas: list[ColumnDelta] = []
    for key in sorted(common_columns):
        delta = _column_delta(key[0], key[1], key[2], base_columns[key], target_columns[key])
        if delta is not None:
            column_deltas.append(delta)

    base_issues = _issue_rows(store, base_run_id)
    target_issues = _issue_rows(store, target_run_id)
    base_keys = {_issue_key(row) for row in base_issues}
    target_keys = {_issue_key(row) for row in target_issues}

    return RunDiff(
        base_run_id=base_run_id,
        target_run_id=target_run_id,
        tables_added=sorted(target_tables.keys() - base_tables.keys()),
        tables_removed=sorted(base_tables.keys() - target_tables.keys()),
        row_count_deltas={
            key: target_tables[key] - base_tables[key]
            for key in sorted(common_tables)
            if target_tables[key] != base_tables[key]
        },
        columns_added=sorted(
            f"{schema}.{table}.{column}"
            for schema, table, column in target_columns.keys() - base_columns.keys()
        ),
        columns_removed=sorted(
            f"{schema}.{table}.{column}"
            for schema, table, column in base_columns.keys() - target_columns.keys()
        ),
        column_deltas=column_deltas,
        new_issues=[row for row in target_issues if _issue_key(row) not in base_keys],
        resolved_issues=[row for row in base_issues if _issue_key(row) not in target_keys],
    )
