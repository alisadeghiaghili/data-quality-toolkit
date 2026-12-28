"""
dqt.ui.api
==========

Thin data-access layer for DQT UI consumers.

All functions read from a ``RunStore`` SQLite file and return plain Python
dicts or lists — no DQT domain models leak through this boundary.  This
ensures that web frontends, desktop UIs, and CLI renderers all share the
same data-access path without coupling to internal dataclasses.

This module is **read-only** and never modifies stored data.

Example::

    from dqt.ui.api import list_runs, get_run_summary, get_run_metrics, get_run_issues

    runs = list_runs("dqt_runs.db")
    summary = get_run_summary("dqt_runs.db", run_id=runs[0]["run_id"])
    metrics = get_run_metrics("dqt_runs.db", run_id=runs[0]["run_id"])
    issues  = get_run_issues("dqt_runs.db", run_id=runs[0]["run_id"])
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dqt.common.storage import RunStore
from dqt.ui.health import (
    DEGRADED,
    HEALTHY,
    UNHEALTHY,
    age_hours,
    format_duration,
    parse_started_at,
    worst_status,
)


def _store(store_path: str | Path) -> RunStore:
    """Return a RunStore instance for the given path."""
    return RunStore(db_path=store_path)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def list_runs(
    store_path: str | Path,
    connection_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return recent pipeline runs from the store.

    Each dict contains the keys: ``run_id``, ``connection_id``,
    ``started_at``, ``ended_at``, ``status``.

    Args:
        store_path: Path to the RunStore SQLite file.
        connection_id: Optional filter by logical connection identifier.
        status: Optional filter by run status
            (``"success"``, ``"failed"``, ``"partial"``).  ``None`` = all.
        limit: Maximum number of rows returned (newest first).

    Returns:
        List of run metadata dicts, ordered by ``started_at`` descending.

    Example::

        runs = list_runs("dqt_runs.db", status="success", limit=10)
    """
    return _store(store_path).load_runs(
        connection_id=connection_id,
        status=status,
        limit=limit,
    )


def get_run_summary(
    store_path: str | Path,
    run_id: str,
) -> dict[str, Any]:
    """Return a summary dict for a single run.

    The summary includes the run metadata plus aggregated counts and an
    overall completeness score computed from stored metrics.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: Identifier of the run to summarise.

    Returns:
        Dict with keys: ``run_id``, ``connection_id``, ``started_at``,
        ``ended_at``, ``status``, ``metric_count``, ``issue_count``,
        ``overall_completeness`` (float 0–1, or ``None`` if no metrics).

    Example::

        summary = get_run_summary("dqt_runs.db", run_id="run-abc123")
        print(summary["overall_completeness"])
    """
    store = _store(store_path)
    runs = store.load_runs(limit=1000)
    run_meta = next((r for r in runs if r["run_id"] == run_id), None)
    if run_meta is None:
        return {"error": f"Run '{run_id}' not found."}

    metrics = store.load_metrics(run_id)
    issues = store.load_issues(run_id)

    completeness_scores = [m["score"] for m in metrics if m["dimension"] == "completeness"]
    overall_completeness: float | None = (
        sum(completeness_scores) / len(completeness_scores) if completeness_scores else None
    )

    return {
        **run_meta,
        "metric_count": len(metrics),
        "issue_count": len(issues),
        "overall_completeness": overall_completeness,
    }


def get_run_metrics(
    store_path: str | Path,
    run_id: str,
    table_name: str | None = None,
    dimension: str | None = None,
) -> list[dict[str, Any]]:
    """Return metric rows for a run, optionally filtered.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: Identifier of the run whose metrics to fetch.
        table_name: Optional filter to a specific table.
        dimension: Optional filter to a specific DQ dimension
            (e.g. ``"completeness"``).

    Returns:
        List of metric dicts with keys: ``run_id``, ``schema_name``,
        ``table_name``, ``column_name``, ``dimension``, ``score``,
        ``value``, ``metadata``.

    Example::

        completeness = get_run_metrics(
            "dqt_runs.db",
            run_id="run-abc123",
            dimension="completeness",
        )
    """
    return _store(store_path).load_metrics(
        run_id=run_id,
        table_name=table_name,
        dimension=dimension,
    )


def get_run_issues(
    store_path: str | Path,
    run_id: str,
    severity: str | None = None,
    table_name: str | None = None,
) -> list[dict[str, Any]]:
    """Return issue rows for a run, optionally filtered.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: Identifier of the run whose issues to fetch.
        severity: Optional filter
            (``"info"``, ``"warning"``, ``"error"``, ``"critical"``).
        table_name: Optional filter to a specific table.

    Returns:
        List of issue dicts with keys: ``issue_id``, ``run_id``,
        ``schema_name``, ``table_name``, ``column_name``, ``dimension``,
        ``severity``, ``message``, ``evidence``, ``rule_name``.

    Example::

        critical = get_run_issues(
            "dqt_runs.db",
            run_id="run-abc123",
            severity="critical",
        )
    """
    return _store(store_path).load_issues(
        run_id=run_id,
        severity=severity,
        table_name=table_name,
    )


def list_tables_for_run(
    store_path: str | Path,
    run_id: str,
) -> list[str]:
    """Return a sorted list of unique table names that have metrics for a run.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The pipeline run to inspect.

    Returns:
        Sorted list of table name strings.

    Example::

        tables = list_tables_for_run("dqt_runs.db", run_id="run-abc123")
    """
    metrics = _store(store_path).load_metrics(run_id)
    seen: set[str] = set()
    for m in metrics:
        if m["table_name"]:
            seen.add(m["table_name"])
    return sorted(seen)


__all__ = [
    "list_runs",
    "get_run_summary",
    "get_run_metrics",
    "get_run_issues",
    "list_tables_for_run",
]


def get_run_rule_results(store_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    """Return the rule summaries for one run.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to read.

    Returns:
        One plain dict per rule evaluated, in rule-name order.

    Example:
        results = get_run_rule_results("dqt_runs.db", run_id="run-001")
    """
    return _store(store_path).load_rule_results(run_id)


def get_run_excluded_tables(store_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    """Return the tables one run excluded, each with the reason it did.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to read.

    Returns:
        One plain dict per excluded table, in (schema, table) order, each
        carrying ``schema_name``, ``table_name`` and ``reason``.

    Example:
        excluded = get_run_excluded_tables("dqt_runs.db", run_id="run-001")
    """
    return _store(store_path).load_excluded_tables(run_id)


def get_fleet_summary(store_path: str | Path) -> list[dict[str, Any]]:
    """Return one aggregated-health row per connection in the store.

    Args:
        store_path: Path to the RunStore SQLite file.

    Returns:
        One plain dict per connection, ordered by ``connection_id``, each
        carrying its run counts and its latest run's status.

    Example:
        fleet = get_fleet_summary("dqt_runs.db")
    """
    return _store(store_path).load_fleet_summary()


def get_dimension_score_history(
    store_path: str | Path, *, limit: int = 20
) -> dict[str, list[dict[str, Any]]]:
    """Return run-level dimension scores across recent runs, grouped per dimension.

    The sparkline feed for the overview: each dimension maps to its rollup
    scores oldest first, the order a line chart wants. A dimension with no
    rollups in the window is simply absent -- the page draws no line rather
    than a flat, reassuring one.

    Args:
        store_path: Path to the RunStore SQLite file.
        limit: How many newest runs to include.

    Returns:
        Dimension name -> list of ``{"when", "score"}`` points, oldest first.

    Example:
        trends = get_dimension_score_history("dqt_runs.db", limit=10)
    """
    rows = _store(store_path).load_dimension_score_history(limit=limit)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["dimension"]), []).append(
            {"when": row["started_at"], "score": row["score"]}
        )
    return grouped


def search_entities(
    store_path: str | Path, query: str, *, limit: int = 20
) -> dict[str, list[dict[str, Any]]]:
    """Return tables, rules and runs whose names match a query.

    The search page's feed: one store read, three categories, each a list
    of plain dicts. The route passes the query through as-is; the store
    escapes LIKE metacharacters, so a query is a substring, not SQL.

    Args:
        store_path: Path to the RunStore SQLite file.
        query: The substring to match.
        limit: Maximum rows per category.

    Returns:
        ``{"tables": [...], "rules": [...], "runs": [...]}``.

    Example:
        results = search_entities("dqt_runs.db", "customers")
    """
    return _store(store_path).search_entities(query, limit=limit)


def get_table_dossier(
    store_path: str | Path, table_name: str, schema_name: str | None = None
) -> dict[str, Any]:
    """Assemble everything DQT knows about one table.

    The dossier: the runs that profiled it (newest first), the newest of
    those runs' column statistics scoped to the table, and that run's
    issues for it. Assembled here so the route stays routing -- the same
    division of labour every other api function keeps.

    Args:
        store_path: Path to the RunStore SQLite file.
        table_name: The table to follow.
        schema_name: Narrow to one schema; ``None`` follows the name across
            schemas (history and issues do; the column statistics are
            filtered to the schema when given).

    Returns:
        A dict with ``table_name``, ``schema_name``, ``history``,
        ``latest_run_id`` (None when never profiled), ``columns`` and
        ``issues``.  A table nobody profiled is an answer: empty lists,
        not an error.

    Example:
        dossier = get_table_dossier("dqt_runs.db", "customers", schema_name="main")
    """
    store = _store(store_path)
    history = store.load_table_history(table_name, schema_name=schema_name)
    latest_run_id = str(history[0]["run_id"]) if history else None
    columns: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    if latest_run_id is not None:
        columns = [
            column
            for column in get_column_details(store_path, latest_run_id)
            if column.get("table_name") == table_name
            and (schema_name is None or column.get("schema_name") == schema_name)
        ]
        issues = store.load_issues(latest_run_id, table_name=table_name)[:50]
    return {
        "table_name": table_name,
        "schema_name": schema_name,
        "history": history,
        "latest_run_id": latest_run_id,
        "columns": columns,
        "issues": issues,
    }


#: Severity order for the aggregated view: what hurts most leads. An
#: unknown severity sorts after every known one, never before.
_SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "error": 1,
    "warning": 2,
    "info": 3,
}


def get_issue_groups(store_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    """Return the run's issues grouped by scope and severity, worst first.

    The aggregated view's feed: the store folds by (schema, table, column,
    dimension, severity) in one GROUP BY; this orders the groups by what
    hurts most -- severity rank, then count descending -- which is the
    order a DBA triages in.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run whose issues to group.

    Returns:
        Group rows (``schema_name``, ``table_name``, ``column_name``,
        ``dimension``, ``severity``, ``issue_count``, ``sample_message``),
        worst first.  Empty when the run has no issues.

    Example:
        groups = get_issue_groups("dqt_runs.db", "run-001")
    """
    groups = _store(store_path).load_issue_groups(run_id)
    groups.sort(
        key=lambda group: (
            _SEVERITY_RANK.get(str(group.get("severity", "")), len(_SEVERITY_RANK)),
            -int(group.get("issue_count", 0)),
        )
    )
    return groups


def _group_key(group: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    """The structural identity of an issue group, comparable across runs.

    Issue ids carry the run they came from, so two runs' ids never match;
    the shape of the problem -- dimension, scope, severity -- is what "the
    same issue" means across time.

    Args:
        group: One group row from ``load_issue_groups``.

    Returns:
        The five-part identity key.

    Example:
        key = _group_key({"dimension": "completeness", "severity": "error"})
    """
    return (
        str(group.get("dimension") or ""),
        str(group.get("schema_name") or ""),
        str(group.get("table_name") or ""),
        str(group.get("column_name") or ""),
        str(group.get("severity") or ""),
    )


def _run_rollups(store: RunStore, run_id: str) -> dict[str, float]:
    """One run's run-level dimension scores, by dimension."""
    return {
        str(row["dimension"]): float(row["score"])
        for row in store.load_metrics(run_id)
        if (row["metadata"] or {}).get("scope") == "run"
    }


def get_run_comparison(store_path: str | Path, run_id_a: str, run_id_b: str) -> dict[str, Any]:
    """Compare two runs: dimension deltas and new/resolved/changed issues.

    "Did my fix work" answered in one page. Scores come from the two runs'
    run-level rollups -- a dimension one run never measured gets ``None``
    on that side, never an invented zero -- ordered biggest movers first.
    Issues are compared as groups (the store's GROUP BY rows), keyed by
    problem shape rather than issue id: ids carry their run, shapes don't.
    A group present only in B is new, only in A is resolved, and in both
    with different counts is changed.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id_a: The older run (the "before").
        run_id_b: The newer run (the "after").

    Returns:
        ``dimensions`` (each ``dimension``/``a``/``b``/``delta``),
        ``new_groups``, ``resolved_groups`` and ``changed_groups`` (each
        ``a_count``/``b_count``/``delta``).

    Example:
        comparison = get_run_comparison("dqt_runs.db", "run-old", "run-new")
    """
    store = _store(store_path)
    scores_a = _run_rollups(store, run_id_a)
    scores_b = _run_rollups(store, run_id_b)

    dimensions: list[dict[str, Any]] = []
    for dimension in sorted(set(scores_a) | set(scores_b)):
        a = scores_a.get(dimension)
        b = scores_b.get(dimension)
        dimensions.append(
            {
                "dimension": dimension,
                "a": a,
                "b": b,
                "delta": (b - a) if (a is not None and b is not None) else None,
            }
        )

    def _mover_key(row: dict[str, Any]) -> tuple[int, float]:
        delta = row["delta"]
        return (1 if delta is None else 0, -(abs(delta) if delta is not None else 0.0))

    dimensions.sort(key=_mover_key)

    groups_a = {_group_key(group): group for group in store.load_issue_groups(run_id_a)}
    groups_b = {_group_key(group): group for group in store.load_issue_groups(run_id_b)}

    def _severity_key(group: Mapping[str, Any]) -> tuple[int, int]:
        return (
            _SEVERITY_RANK.get(str(group.get("severity", "")), len(_SEVERITY_RANK)),
            -int(group.get("issue_count", 0)),
        )

    new_groups = sorted(
        (groups_b[key] for key in groups_b.keys() - groups_a.keys()), key=_severity_key
    )
    resolved_groups = sorted(
        (groups_a[key] for key in groups_a.keys() - groups_b.keys()), key=_severity_key
    )
    changed_groups: list[dict[str, Any]] = []
    for key in groups_a.keys() & groups_b.keys():
        a_count = int(groups_a[key]["issue_count"])
        b_count = int(groups_b[key]["issue_count"])
        if a_count != b_count:
            changed_groups.append(
                {
                    "dimension": key[0],
                    "severity": key[4],
                    "table_name": groups_a[key].get("table_name"),
                    "column_name": groups_a[key].get("column_name"),
                    "a_count": a_count,
                    "b_count": b_count,
                    "delta": b_count - a_count,
                }
            )

    return {
        "dimensions": dimensions,
        "new_groups": new_groups,
        "resolved_groups": resolved_groups,
        "changed_groups": changed_groups,
    }


def get_rule_history(
    store_path: str | Path, rule_name: str, limit: int = 50
) -> list[dict[str, Any]]:
    """Return one rule's results across runs, newest first.

    Args:
        store_path: Path to the RunStore SQLite file.
        rule_name: The rule to follow.
        limit: Maximum entries returned.

    Returns:
        Plain dicts carrying the rule's counts and the run's timestamp.

    Example:
        history = get_rule_history("dqt_runs.db", rule_name="not-null-email")
    """
    return _store(store_path).load_rule_history(rule_name, limit=limit)


def get_column_details(store_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    """Return one entry per profiled column, read back from a stored run.

    The HTML report builds the same view from a live ``PipelineResult``;
    the screens cannot, because they serve a run that finished last night.
    The statistics survive that gap because `F1` writes them into the
    completeness metric's metadata rather than only into the profile object.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to read.

    Returns:
        Dicts with ``schema_name``, ``table_name``, ``column_name``,
        ``semantic_type``, ``null_count``, ``distinct_count``, ``min_value``,
        ``max_value``, ``mean_value`` and ``score``. Sorted by table then
        column, so the screen is stable between refreshes.

    Example:
        columns = get_column_details("dqt_runs.db", run_id="run-001")
    """
    # The semantic type rides on the *validity* metric, not the completeness
    # one -- classification is what produces it, and validity is what
    # classification scores. Reading it off the completeness metric returned
    # "n/a" for every column even when classification had run, which is the
    # kind of wrong that looks like a disabled feature.
    semantic_types = {
        (metric.get("table_name"), metric.get("column_name")): (metric.get("metadata") or {}).get(
            "semantic_type"
        )
        for metric in get_run_metrics(store_path, run_id, dimension="validity")
    }

    rows: list[dict[str, Any]] = []
    for metric in get_run_metrics(store_path, run_id, dimension="completeness"):
        if not metric.get("column_name"):
            continue
        metadata = metric.get("metadata") or {}
        rows.append(
            {
                "schema_name": metric.get("schema_name"),
                "table_name": metric.get("table_name"),
                "column_name": metric.get("column_name"),
                "semantic_type": semantic_types.get(
                    (metric.get("table_name"), metric.get("column_name"))
                ),
                "null_count": metric.get("value"),
                "distinct_count": metadata.get("distinct_count"),
                "min_value": metadata.get("min_value"),
                "max_value": metadata.get("max_value"),
                "mean_value": metadata.get("mean_value"),
                "score": metric.get("score"),
            }
        )
    return sorted(rows, key=lambda row: (str(row["table_name"]), str(row["column_name"])))


def get_score_changes(store_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    """Return the dimension scores that fell since the previous run.

    Reads the deltas `F8` writes onto each metric, so this asks the store a
    question rather than recomputing a comparison the pipeline already made.

    Only falls, and only where a previous observation exists. A run with no
    predecessor returns nothing rather than a list of zeroes -- the same
    distinction `F8` makes between no drift and zero drift, kept at the
    point it would otherwise be lost.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to read.

    Returns:
        Dicts with ``table_name``, ``column_name``, ``dimension``,
        ``previous_score``, ``score`` and ``delta``, worst fall first.

    Example:
        changes = get_score_changes("dqt_runs.db", run_id="run-001")
    """
    changes: list[dict[str, Any]] = []
    for metric in get_run_metrics(store_path, run_id):
        metadata = metric.get("metadata") or {}
        delta = metadata.get("delta")
        if not isinstance(delta, int | float) or delta >= 0 or not metric.get("dimension"):
            continue
        changes.append(
            {
                "table_name": metric.get("table_name"),
                "column_name": metric.get("column_name"),
                "dimension": metric.get("dimension"),
                "previous_score": metadata.get("previous_score"),
                "score": metric.get("score"),
                "delta": delta,
            }
        )
    return sorted(changes, key=lambda row: float(row["delta"]))


def get_issue_counts_by_severity(store_path: str | Path, run_id: str) -> dict[str, int]:
    """Return how many issues of each severity a run produced.

    Grouped in the database rather than by counting a loaded list: the size
    of that list is exactly how bad the data is, which is the wrong thing for
    a page's cost to depend on.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to count.

    Returns:
        Severity to count, absent where there are none.

    Example:
        counts = get_issue_counts_by_severity("dqt_runs.db", run_id="run-001")
    """
    return _store(store_path).count_issues_by_severity(run_id)


def get_issue_counts_by_dimension(store_path: str | Path, run_id: str) -> dict[str, int]:
    """Return how many issues of each dimension a run produced.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to count.

    Returns:
        Dimension to count, absent where there are none.

    Example:
        counts = get_issue_counts_by_dimension("dqt_runs.db", run_id="run-001")
    """
    return _store(store_path).count_issues_by_dimension(run_id)


def get_dimension_scores(store_path: str | Path, run_id: str) -> dict[str, float]:
    """Return a run's mean score per dimension.

    A dimension nothing measured is absent rather than zero. The screens rely
    on that distinction: absent renders as "not measured" and zero renders as
    a measured failure, and they are different claims.

    Args:
        store_path: Path to the RunStore SQLite file.
        run_id: The run to read.

    Returns:
        Dimension to mean score.

    Example:
        scores = get_dimension_scores("dqt_runs.db", run_id="run-001")
    """
    return _store(store_path).average_score_by_dimension(run_id)


def get_metric_score_trend(
    store_path: str | Path,
    *,
    schema_name: str | None,
    table_name: str | None,
    column_name: str | None,
    dimension: str | None,
    metric_name: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return one metric's score history across runs, oldest first.

    ``RunStore.load_metric_history`` returns observations newest-first (to match
    ``load_rule_history``).  A trend chart wants the opposite -- the oldest point
    on the left -- so this reorders them and keeps the three fields a chart
    consumer reads: ``run_id``, ``when`` (the run's ``started_at``) and ``score``.
    Feed the result to :func:`dqt.viz.trend_line` to draw the series.

    Args:
        store_path: Path to the RunStore SQLite file.
        schema_name: Schema the metric is scoped to, or None.
        table_name: Table the metric is scoped to, or None.
        column_name: Column the metric is scoped to, or None.
        dimension: The quality dimension, or None for a measurement.
        metric_name: The measurement's name, or None for a dimension.
        limit: Most observations to return.

    Returns:
        Dicts with ``run_id``, ``when`` and ``score``, oldest first.  Empty when
        the metric was never observed -- absence is an answer, not an error.

    Example::

        trend = get_metric_score_trend(
            "dqt_runs.db",
            schema_name="main",
            table_name="orders",
            column_name="email",
            dimension="completeness",
        )
    """
    history = _store(store_path).load_metric_history(
        schema_name=schema_name,
        table_name=table_name,
        column_name=column_name,
        dimension=dimension,
        metric_name=metric_name,
        limit=limit,
    )
    return [
        {"run_id": row["run_id"], "when": row["started_at"], "score": row["score"]}
        for row in reversed(history)
    ]


# ---------------------------------------------------------------------------
# JSON health report for external monitors
# ---------------------------------------------------------------------------


def _envelope(started: float, entries: dict[str, Any]) -> dict[str, Any]:
    """Wrap collected entries in the contract's envelope.

    Args:
        started: Monotonic instant the report began assembling.
        entries: The checks that were actually performed, keyed by name.

    Returns:
        The envelope: worst status, total duration, entries.

    Example:
        envelope = _envelope(time.perf_counter(), {})
    """
    return {
        "status": worst_status(entry["status"] for entry in entries.values()),
        "totalDuration": format_duration(time.perf_counter() - started),
        "entries": entries,
    }


def get_health_report(
    store_path: str | Path,
    *,
    max_age_hours: float,
    min_score: float | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the JSON health report for this store.

    Three checks, each one a real operation rather than metadata -- the
    guide: "metadata alone does not test a dependency":

    - **run store** -- the dependency the UI actually serves from: open the
      store and read from it. Unreadable is Unhealthy, and the dependency
      checks below are not performed (the report publishes only what it
      checked).
    - **latest run** -- is the scheduled pipeline actually running? The
      newest run's age against *max_age_hours*. A store with no runs, or a
      newest run older than the window, is Unhealthy: that is the silent
      failure no in-run alert can catch, because nothing ran to fire it.
    - **score floor** -- only when *min_score* is given: the newest run's
      mean run-level dimension score against the floor. Below it is
      Degraded, not Unhealthy -- the service works, the data is under the
      declared standard, and the red channel for quality is the alerting
      webhook, not this report.

    Args:
        store_path: Path to the RunStore SQLite file.
        max_age_hours: How old the newest run may be before the pipeline is
            considered not running.
        min_score: The score floor, or None to publish no floor check.
        now: Reference instant; None means the current time. Injectable so
            tests judge staleness deterministically.

    Returns:
        The contract envelope. Durations are contract strings; the data
        fields carry identity and small measurements, never credentials.

    Example::

        report = get_health_report("dqt_runs.db", max_age_hours=26.0,
                                   min_score=0.9)
        if report["status"] == "Unhealthy":
            ...
    """
    started = time.perf_counter()
    reference = datetime.now(UTC) if now is None else now
    entries: dict[str, Any] = {}

    check_started = time.perf_counter()
    store_error: str | None = None
    runs: list[dict[str, Any]] = []
    try:
        runs = _store(store_path).load_runs(limit=1)
    except Exception as exc:
        # Any read failure means the dependency is down. The message of a
        # local store error names a path, never a credential.
        store_error = str(exc)
    entries["run store"] = {
        "status": UNHEALTHY if store_error else HEALTHY,
        "duration": format_duration(time.perf_counter() - check_started),
        "description": (
            f"the run store is not readable: {store_error}"
            if store_error
            else "the run store answered a read-only query"
        ),
        "data": {"store": str(store_path)},
        "tags": ["ready", "db"],
    }
    if store_error is not None:
        return _envelope(started, entries)

    check_started = time.perf_counter()
    latest: dict[str, Any] | None = runs[0] if runs else None
    if latest is None:
        entries["latest run"] = {
            "status": UNHEALTHY,
            "duration": format_duration(time.perf_counter() - check_started),
            "description": (
                "no runs recorded — the scheduled pipeline has not run, "
                "or has never written to this store"
            ),
            "data": {},
            "tags": ["ready"],
        }
    else:
        try:
            age = age_hours(parse_started_at(str(latest["started_at"])), reference)
        except ValueError:
            entries["latest run"] = {
                "status": UNHEALTHY,
                "duration": format_duration(time.perf_counter() - check_started),
                "description": (
                    "the newest run's started_at is not a valid timestamp: "
                    f"{latest['started_at']!r}"
                ),
                "data": {"runId": str(latest["run_id"])},
                "tags": ["ready"],
            }
            latest = None
        else:
            if age > max_age_hours:
                status = UNHEALTHY
                description = (
                    f"the newest run started {age:.1f} h ago, beyond the "
                    f"{max_age_hours:g} h window: the scheduled pipeline "
                    "is not running"
                )
            else:
                status = HEALTHY
                description = f"the newest run started {age:.1f} h ago"
            entries["latest run"] = {
                "status": status,
                "duration": format_duration(time.perf_counter() - check_started),
                "description": description,
                "data": {
                    "runId": str(latest["run_id"]),
                    "startedAt": str(latest["started_at"]),
                    "runStatus": str(latest["status"]),
                    "ageHours": round(age, 2),
                },
                "tags": ["ready"],
            }

    if min_score is not None and latest is not None:
        check_started = time.perf_counter()
        metrics = _store(store_path).load_metrics(str(latest["run_id"]))
        scores = [
            float(row["score"]) for row in metrics if (row["metadata"] or {}).get("scope") == "run"
        ]
        if scores:
            mean = sum(scores) / len(scores)
            status = HEALTHY if mean >= min_score else DEGRADED
            description = f"the newest run's mean dimension score is {mean:.3f}, " + (
                f"at or above the {min_score:.3f} floor"
                if status == HEALTHY
                else f"below the {min_score:.3f} floor"
            )
            data: dict[str, Any] = {
                "runId": str(latest["run_id"]),
                "floor": min_score,
                "score": round(mean, 4),
            }
        else:
            status = UNHEALTHY
            description = "the newest run has no run-level scores to judge"
            data = {"runId": str(latest["run_id"]), "floor": min_score}
        entries["score floor"] = {
            "status": status,
            "duration": format_duration(time.perf_counter() - check_started),
            "description": description,
            "data": data,
            "tags": ["ready"],
        }

    return _envelope(started, entries)
