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
"""

from __future__ import annotations

from typing import Any

from dqt.common.models import DQIssue, DQMetric, MonitoringConfig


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
