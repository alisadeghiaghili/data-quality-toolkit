"""Grounded unit tests for ``dqt.ui.api`` (NEW-D).

The whole ``dqt.ui`` package had zero tests. `api.py` is the read-only
data-access layer every UI consumer goes through, so an error here is
invisible until it reaches a screen.

Every expectation below is derived by hand from the literal fixture in
``_seed``: four metrics, three of them ``completeness`` with scores 1.0, 0.5
and 0.0, and two issues. Nothing is obtained by calling the code and
asserting it equals itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from dqt.common.models import DQIssue, DQMetric, PipelineResult, RuleRunResult
from dqt.common.storage import RunStore
from dqt.ui.api import (
    get_dimension_score_history,
    get_issue_groups,
    get_rule_history,
    get_run_comparison,
    get_run_issues,
    get_run_metrics,
    get_run_rule_results,
    get_run_summary,
    get_table_dossier,
    list_runs,
    list_tables_for_run,
    search_entities,
)

RUN_ID = "run-001"


def _metric(dimension: str, score: float, table: str, column: str | None = None) -> DQMetric:
    """Build one metric for the fixture.

    Args:
        dimension: Metric dimension, e.g. ``"completeness"``.
        score: Normalised score in [0, 1].
        table: Table the metric belongs to.
        column: Column the metric belongs to, or None for table-level.

    Returns:
        A DQMetric ready to be saved to a RunStore.

    Example:
        metric = _metric("completeness", 1.0, "orders", "id")
    """
    return DQMetric(
        run_id=RUN_ID,
        # A raw measurement is not a quality dimension (NEW-A): only the six
        # documented dimensions may travel in `dimension`.
        dimension=dimension if dimension in {"completeness"} else None,
        metric_name=None if dimension in {"completeness"} else dimension,
        score=score,
        schema_name="main",
        table_name=table,
        column_name=column,
        value=score,
        metadata={},
    )


def _issue(severity: str, table: str, column: str) -> DQIssue:
    """Build one issue for the fixture.

    Args:
        severity: One of ``"info"``, ``"warning"``, ``"error"``, ``"critical"``.
        table: Table the issue belongs to.
        column: Column the issue belongs to.

    Returns:
        A DQIssue ready to be saved to a RunStore.

    Example:
        issue = _issue("error", "orders", "email")
    """
    return DQIssue(
        issue_id=f"{RUN_ID}:{table}:{column}",
        run_id=RUN_ID,
        dimension="completeness",
        severity=severity,  # type: ignore[arg-type]
        message=f"Column '{column}' contains NULL values.",
        evidence={"null_count": 1, "row_count": 2},
        schema_name="main",
        table_name=table,
        column_name=column,
        rule_name=None,
    )


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    """Seed a RunStore with one run whose contents are known by hand.

    The fixture holds four metrics -- three ``completeness`` with scores
    1.0, 0.5 and 0.0, plus one ``row_count`` -- two issues over tables
    ``orders`` and ``customers``, and two rule summaries, one of which
    matched nothing (`NEW-S`).

    Args:
        tmp_path: pytest temporary directory.

    Returns:
        Path to the seeded SQLite store.

    Example:
        runs = list_runs(store_path)
    """
    db = tmp_path / "runs.db"
    store = RunStore(db_path=db)
    store.init_schema()
    store.save_run(
        PipelineResult(
            run_id=RUN_ID,
            connection_id="conn-a",
            started_at=datetime(2026, 9, 4, 10, 0, tzinfo=UTC),
            ended_at=datetime(2026, 9, 4, 10, 1, tzinfo=UTC),
            status="success",
            metrics=[
                _metric("completeness", 1.0, "orders", "id"),
                _metric("completeness", 0.5, "orders", "email"),
                _metric("completeness", 0.0, "customers", "phone"),
                _metric("row_count", 1.0, "orders"),
            ],
            issues=[
                _issue("warning", "orders", "email"),
                _issue("error", "customers", "phone"),
            ],
            rules_run=[
                RuleRunResult(
                    run_id=RUN_ID,
                    rule_name="not-null-email",
                    targets_checked=2,
                    targets_failed=1,
                    targets_error=0,
                ),
                # Matched nothing: the signal a rule set has rotted, and the
                # one a screen must be able to surface.
                RuleRunResult(
                    run_id=RUN_ID,
                    rule_name="orphan-rule",
                    targets_checked=0,
                    targets_failed=0,
                    targets_error=0,
                ),
            ],
        )
    )
    return db


def test_list_runs_returns_the_saved_run(store_path: Path) -> None:
    """One run was saved, so exactly one run comes back, with its metadata."""
    runs = list_runs(store_path)

    assert len(runs) == 1
    assert runs[0]["run_id"] == RUN_ID
    assert runs[0]["connection_id"] == "conn-a"
    assert runs[0]["status"] == "success"


def test_list_runs_filters_do_not_match_everything(store_path: Path) -> None:
    """Filters must actually filter, not be accepted and ignored.

    A filter that is silently dropped is the exact defect `NEW-H` was: the
    CLI accepted ``rule_files`` and never forwarded it, so runs reported
    success having checked nothing.
    """
    assert list_runs(store_path, connection_id="conn-a") != []
    assert list_runs(store_path, connection_id="no-such-conn") == []
    assert list_runs(store_path, status="success") != []
    assert list_runs(store_path, status="failed") == []


def test_run_summary_averages_only_completeness_metrics(store_path: Path) -> None:
    """Overall completeness is the mean of completeness metrics alone.

    Ground truth: the fixture's completeness scores are 1.0, 0.5 and 0.0, so
    the mean is 1.5 / 3 = 0.5. The fourth metric has dimension ``row_count``
    and a score of 1.0; if it were wrongly included the mean would be
    2.5 / 4 = 0.625. The two values differ, so this fixture actually
    discriminates between the correct and the naive implementation.
    """
    summary = get_run_summary(store_path, run_id=RUN_ID)

    assert summary["overall_completeness"] == 0.5
    assert summary["metric_count"] == 4
    assert summary["issue_count"] == 2
    assert summary["connection_id"] == "conn-a"


def test_run_summary_reports_a_missing_run_rather_than_raising(store_path: Path) -> None:
    """An unknown run yields an error dict, not an exception or empty summary."""
    summary = get_run_summary(store_path, run_id="does-not-exist")

    assert "error" in summary
    assert "does-not-exist" in summary["error"]
    assert "overall_completeness" not in summary


def test_metrics_and_issues_can_be_filtered(store_path: Path) -> None:
    """Dimension, table and severity filters select the hand-known subsets.

    Ground truth from the fixture: three completeness metrics, one row_count;
    three metrics on ``orders``; one ``error`` issue, on ``customers``.
    """
    assert len(get_run_metrics(store_path, run_id=RUN_ID)) == 4
    assert len(get_run_metrics(store_path, run_id=RUN_ID, dimension="completeness")) == 3
    assert len(get_run_metrics(store_path, run_id=RUN_ID, table_name="orders")) == 3

    assert len(get_run_issues(store_path, run_id=RUN_ID)) == 2
    errors = get_run_issues(store_path, run_id=RUN_ID, severity="error")
    assert [i["table_name"] for i in errors] == ["customers"]


def test_list_tables_is_sorted_and_deduplicated(store_path: Path) -> None:
    """Table names come back sorted and unique.

    Ground truth: metrics reference ``orders`` three times and ``customers``
    once, so the result is exactly ``["customers", "orders"]`` -- sorted, and
    with ``orders`` appearing once rather than three times.
    """
    assert list_tables_for_run(store_path, run_id=RUN_ID) == ["customers", "orders"]


# ---------------------------------------------------------------------------
# Rule results (NEW-S)
# ---------------------------------------------------------------------------
#
# The Rules screen in docs/PLAN-VIZ-UI.md reads through this layer like every
# other consumer. These pass through to RunStore, so what is asserted here is
# the boundary contract -- plain dicts, no domain model -- rather than the
# arithmetic, which tests/unit/common/test_store_rule_results.py owns.


def test_rule_results_come_back_as_plain_dicts(store_path: Path) -> None:
    """No domain model crosses this boundary, for rules as for everything else.

    A ``RuleRunResult`` reaching a template would couple the UI to an internal
    dataclass, which is the coupling this module exists to prevent.
    """
    results = get_run_rule_results(store_path, run_id=RUN_ID)

    assert results == [
        {
            "run_id": RUN_ID,
            "rule_name": "not-null-email",
            "targets_checked": 2,
            "targets_failed": 1,
            "targets_error": 0,
        },
        {
            "run_id": RUN_ID,
            "rule_name": "orphan-rule",
            "targets_checked": 0,
            "targets_failed": 0,
            "targets_error": 0,
        },
    ]


def test_rule_history_is_readable_through_the_same_layer(store_path: Path) -> None:
    """One run in the fixture, so one entry, carrying the run's timestamp."""
    history = get_rule_history(store_path, rule_name="not-null-email")

    assert len(history) == 1
    assert history[0]["run_id"] == RUN_ID
    assert history[0]["targets_failed"] == 1
    assert "started_at" in history[0]


def test_an_unknown_run_yields_no_rule_results_rather_than_raising(
    store_path: Path,
) -> None:
    """Consistent with the rest of this layer: absence is an answer."""
    assert get_run_rule_results(store_path, run_id="no-such-run") == []


def test_metric_score_trend_is_chronological_for_trend_line(tmp_path: Path) -> None:
    """get_metric_score_trend flips the store's newest-first history into the
    oldest-first order ``viz.trend_line`` draws, and shapes each observation to
    the ``run_id`` / ``when`` / ``score`` a chart consumer reads."""
    from dqt.ui.api import get_metric_score_trend

    db = tmp_path / "trend.db"
    store = RunStore(db_path=db)
    store.init_schema()
    for run_id, day, score in (
        ("run-old", 1, 0.25),
        ("run-mid", 2, 0.5),
        ("run-new", 3, 1.0),
    ):
        store.save_run(
            PipelineResult(
                run_id=run_id,
                connection_id="conn-a",
                started_at=datetime(2026, 9, day, 10, 0, tzinfo=UTC),
                ended_at=datetime(2026, 9, day, 10, 1, tzinfo=UTC),
                status="success",
                metrics=[
                    DQMetric(
                        run_id=run_id,
                        dimension="completeness",
                        metric_name=None,
                        score=score,
                        schema_name="main",
                        table_name="orders",
                        column_name="email",
                        value=score,
                        metadata={},
                    )
                ],
            )
        )

    trend = get_metric_score_trend(
        db,
        schema_name="main",
        table_name="orders",
        column_name="email",
        dimension="completeness",
    )

    assert [row["score"] for row in trend] == [0.25, 0.5, 1.0]
    assert [row["run_id"] for row in trend] == ["run-old", "run-mid", "run-new"]
    assert all({"run_id", "when", "score"} <= set(row) for row in trend)


def test_get_dimension_score_history_groups_per_dimension_oldest_first(tmp_path: Path) -> None:
    """The sparkline feed: run-level rollups grouped per dimension, oldest
    first -- the page draws the line in the order the runs happened."""
    db = tmp_path / "history.db"
    store = RunStore(db_path=db)
    store.init_schema()
    for run_id, day, completeness, validity in (
        ("run-old", 1, 0.5, 0.4),
        ("run-new", 2, 0.9, 0.8),
    ):
        store.save_run(
            PipelineResult(
                run_id=run_id,
                connection_id="c",
                started_at=datetime(2026, 7, day, 10, tzinfo=UTC),
                ended_at=datetime(2026, 7, day, 10, 5, tzinfo=UTC),
                status="success",
                metrics=[
                    DQMetric(
                        run_id=run_id,
                        dimension="completeness",
                        score=completeness,
                        metadata={"scope": "run", "rolled_up_from": 2},
                    ),
                    DQMetric(
                        run_id=run_id,
                        dimension="validity",
                        score=validity,
                        metadata={"scope": "run", "rolled_up_from": 2},
                    ),
                ],
            )
        )

    grouped = get_dimension_score_history(db)

    assert set(grouped) == {"completeness", "validity"}
    assert [point["score"] for point in grouped["completeness"]] == [0.5, 0.9]
    assert str(grouped["completeness"][0]["when"]).startswith("2026-07-01")


def test_search_entities_delegates_to_the_store(tmp_path: Path) -> None:
    """The route goes through the api like everything else; an empty store
    finds nothing and says so with empty lists, not an error."""
    db = tmp_path / "search.db"
    RunStore(db_path=db).init_schema()

    results = search_entities(db, "orders")

    assert results == {"tables": [], "rules": [], "runs": []}


def test_get_issue_groups_orders_by_severity_then_count(tmp_path: Path) -> None:
    """The aggregated view leads with what hurts most: critical before
    error before warning, most populous first within a severity."""
    db = tmp_path / "groups.db"
    store = RunStore(db_path=db)
    store.init_schema()
    store.save_run(
        PipelineResult(
            run_id="run-1",
            connection_id="c",
            started_at=datetime(2026, 7, 1, 10, tzinfo=UTC),
            ended_at=datetime(2026, 7, 1, 10, 5, tzinfo=UTC),
            status="success",
            issues=[
                DQIssue(
                    issue_id="w1",
                    run_id="run-1",
                    dimension="validity",
                    severity="warning",
                    message="w",
                    table_name="t",
                ),
                DQIssue(
                    issue_id="e1",
                    run_id="run-1",
                    dimension="completeness",
                    severity="error",
                    message="e1",
                    table_name="t",
                    column_name="c",
                ),
                DQIssue(
                    issue_id="e2",
                    run_id="run-1",
                    dimension="completeness",
                    severity="error",
                    message="e2",
                    table_name="t",
                    column_name="c",
                ),
                DQIssue(
                    issue_id="c1",
                    run_id="run-1",
                    dimension="uniqueness",
                    severity="critical",
                    message="c",
                    table_name="t",
                ),
            ],
        )
    )

    groups = get_issue_groups(db, "run-1")

    assert [str(group["severity"]) for group in groups] == [
        "critical",
        "error",
        "warning",
    ]
    assert groups[1]["issue_count"] == 2


def test_get_run_comparison_computes_deltas_and_issue_diffs(tmp_path: Path) -> None:
    """The comparison: dimension deltas (biggest movers first) plus the
    new/resolved/changed issue-group diffs between two runs."""
    db = tmp_path / "compare.db"
    store = RunStore(db_path=db)
    store.init_schema()

    def _rollup(run_id: str, dimension: str, score: float) -> DQMetric:
        return DQMetric(
            run_id=run_id,
            dimension=dimension,
            score=score,
            metadata={"scope": "run", "rolled_up_from": 2},
        )

    store.save_run(
        PipelineResult(
            run_id="run-a",
            connection_id="c",
            started_at=datetime(2026, 7, 1, 10, tzinfo=UTC),
            ended_at=datetime(2026, 7, 1, 10, 5, tzinfo=UTC),
            status="success",
            metrics=[
                _rollup("run-a", "completeness", 0.9),
                _rollup("run-a", "validity", 0.8),
            ],
            issues=[
                DQIssue(
                    issue_id="a1",
                    run_id="run-a",
                    dimension="completeness",
                    severity="error",
                    message="x",
                    table_name="t",
                    column_name="c",
                ),
                DQIssue(
                    issue_id="a2",
                    run_id="run-a",
                    dimension="validity",
                    severity="warning",
                    message="y",
                    table_name="t",
                    column_name="d",
                ),
            ],
        )
    )
    store.save_run(
        PipelineResult(
            run_id="run-b",
            connection_id="c",
            started_at=datetime(2026, 7, 2, 10, tzinfo=UTC),
            ended_at=datetime(2026, 7, 2, 10, 5, tzinfo=UTC),
            status="success",
            metrics=[_rollup("run-b", "completeness", 0.95)],
            issues=[
                DQIssue(
                    issue_id="b1",
                    run_id="run-b",
                    dimension="completeness",
                    severity="error",
                    message="x",
                    table_name="t",
                    column_name="c",
                ),
                DQIssue(
                    issue_id="b2",
                    run_id="run-b",
                    dimension="completeness",
                    severity="error",
                    message="x",
                    table_name="t",
                    column_name="c",
                ),
                DQIssue(
                    issue_id="b3",
                    run_id="run-b",
                    dimension="uniqueness",
                    severity="critical",
                    message="z",
                    table_name="t",
                    column_name="e",
                ),
            ],
        )
    )

    comparison = get_run_comparison(db, "run-a", "run-b")

    dims = {row["dimension"]: row for row in comparison["dimensions"]}
    assert dims["completeness"]["delta"] == pytest.approx(0.05)
    # A dimension one run never measured: both sides present as None, no
    # invented delta.
    assert dims["validity"]["b"] is None
    assert dims["validity"]["delta"] is None
    # Biggest movers first; the unmeasured dimension sorts last.
    assert [row["dimension"] for row in comparison["dimensions"]] == [
        "completeness",
        "validity",
    ]
    # Issue groups: the completeness/error group doubled (changed), the
    # validity/warning group vanished (resolved), the uniqueness/critical
    # group appeared (new).
    assert len(comparison["changed_groups"]) == 1
    changed = comparison["changed_groups"][0]
    assert changed["a_count"] == 1
    assert changed["b_count"] == 2
    assert changed["delta"] == 1
    assert len(comparison["resolved_groups"]) == 1
    assert len(comparison["new_groups"]) == 1


def test_get_table_dossier_assembles_history_columns_and_issues(tmp_path: Path) -> None:
    """The dossier: the runs that profiled the table, its latest column
    statistics, and the latest run's issues for it -- assembled in one call
    so the route stays routing."""
    db = tmp_path / "dossier.db"
    store = RunStore(db_path=db)
    store.init_schema()
    store.save_run(
        PipelineResult(
            run_id="run-old",
            connection_id="c",
            started_at=datetime(2026, 7, 1, 10, tzinfo=UTC),
            ended_at=datetime(2026, 7, 1, 10, 5, tzinfo=UTC),
            status="success",
            metrics=[
                DQMetric(
                    run_id="run-old",
                    dimension="completeness",
                    score=0.5,
                    schema_name="main",
                    table_name="orders",
                    column_name="email",
                    metadata={},
                ),
            ],
        )
    )
    store.save_run(
        PipelineResult(
            run_id="run-new",
            connection_id="c",
            started_at=datetime(2026, 7, 2, 10, tzinfo=UTC),
            ended_at=datetime(2026, 7, 2, 10, 5, tzinfo=UTC),
            status="success",
            metrics=[
                DQMetric(
                    run_id="run-new",
                    dimension="completeness",
                    score=0.9,
                    schema_name="main",
                    table_name="orders",
                    column_name="email",
                    metadata={},
                ),
            ],
            issues=[
                DQIssue(
                    issue_id="run-new:orders:email",
                    run_id="run-new",
                    dimension="completeness",
                    severity="error",
                    message="null email",
                    schema_name="main",
                    table_name="orders",
                    column_name="email",
                ),
            ],
        )
    )

    dossier = get_table_dossier(db, "orders")

    assert dossier["table_name"] == "orders"
    assert [row["run_id"] for row in dossier["history"]] == ["run-new", "run-old"]
    assert dossier["latest_run_id"] == "run-new"
    # Columns come from the latest run only, scoped to the table.
    assert dossier["columns"], "the latest run profiled orders.email"
    assert all(column.get("table_name") == "orders" for column in dossier["columns"])
    assert [issue["issue_id"] for issue in dossier["issues"]] == ["run-new:orders:email"]


def test_get_table_dossier_for_an_unknown_table_is_empty_not_an_error(
    tmp_path: Path,
) -> None:
    """A table nobody profiled is an answer: empty history, no crash."""
    db = tmp_path / "empty.db"
    RunStore(db_path=db).init_schema()

    dossier = get_table_dossier(db, "ghosts")

    assert dossier["history"] == []
    assert dossier["latest_run_id"] is None
    assert dossier["columns"] == []
    assert dossier["issues"] == []
