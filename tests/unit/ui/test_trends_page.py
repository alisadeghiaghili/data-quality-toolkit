"""The trends screen turns a metric's stored score history into a chart.

``get_metric_score_trend`` (``dqt.ui.api``) hands back the oldest-first series
and ``dqt.viz.trend_line`` draws it.  ``trends_page`` is the pure glue between
them: data in, HTML out.  That keeps the whole screen assertable without a
server -- the same contract every other page function in ``dqt.ui.pages``
keeps, and the reason this test needs no database.
"""

from __future__ import annotations

from dqt.ui.pages import trends_page


def test_trends_page_draws_one_trend_chart_per_metric() -> None:
    """Each metric becomes one ``trend_line`` chart, labelled by the metric."""
    html = trends_page(
        metric_trends=[
            (
                "orders.email",
                [
                    {"run_id": "r1", "when": "2026-09-01", "score": 0.5},
                    {"run_id": "r2", "when": "2026-09-02", "score": 0.9},
                ],
            ),
        ]
    )
    assert "dqt-trend" in html  # the trend SVG that viz.trend_line emits
    assert "orders.email" in html  # the metric label reaches the page


def test_trends_page_shows_an_empty_state_when_there_are_no_trends() -> None:
    """No trends is an answer, not a blank page or a crash."""
    html = trends_page(metric_trends=[])
    assert "empty" in html


def test_a_multi_point_series_gets_a_descriptive_band() -> None:
    """The trends band is the series' own spread (mean +/- stdev), drawn."""
    html = trends_page(
        metric_trends=[
            (
                "orders.email",
                [
                    {"run_id": "r1", "when": "2026-09-01", "score": 0.5},
                    {"run_id": "r2", "when": "2026-09-02", "score": 0.9},
                    {"run_id": "r3", "when": "2026-09-03", "score": 0.7},
                ],
            ),
        ]
    )
    # Assert on the drawn rect, not the bare class: the stylesheet is inlined
    # in every page, so the class name is always present.
    assert '<rect class="dqt-trend-band"' in html


def test_a_single_point_series_has_no_band() -> None:
    """One observation has no spread to describe, so no band is drawn."""
    html = trends_page(
        metric_trends=[
            ("orders.email", [{"run_id": "r1", "when": "2026-09-01", "score": 0.5}]),
        ]
    )
    assert '<rect class="dqt-trend-band"' not in html


def test_trends_route_draws_the_latest_run_column_trends(monkeypatch, tmp_path) -> None:
    """``/ui/trends`` discovers the newest successful run's column metrics and
    renders their trends, end to end through a store seeded with two runs."""
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    from dqt.common.models import DQMetric, PipelineResult
    from dqt.common.storage import RunStore
    from dqt.ui.app import app

    db = tmp_path / "runs.db"
    store = RunStore(db_path=db)
    store.init_schema()
    for run_id, day, score in (("run-old", 1, 0.5), ("run-new", 2, 0.9)):
        store.save_run(
            PipelineResult(
                run_id=run_id,
                connection_id="c",
                started_at=datetime(2026, 9, day, 10, tzinfo=UTC),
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
    monkeypatch.setenv("DQT_STORE_PATH", str(db))

    html = TestClient(app).get("/ui/trends").text

    assert "dqt-trend" in html
    assert "orders.email" in html


def test_trends_route_renders_empty_state_without_a_successful_run(monkeypatch, tmp_path) -> None:
    """An empty store has no run to follow, so the screen says so instead of
    crashing or drawing a phantom chart."""
    from fastapi.testclient import TestClient

    from dqt.common.storage import RunStore
    from dqt.ui.app import app

    db = tmp_path / "runs.db"
    RunStore(db_path=db).init_schema()
    monkeypatch.setenv("DQT_STORE_PATH", str(db))

    html = TestClient(app).get("/ui/trends").text

    assert "empty" in html


def test_trends_route_skips_metrics_without_a_column(monkeypatch, tmp_path) -> None:
    """The trends screen charts column-level metrics.  A metric carrying no
    column is table-level, so it is skipped rather than charted under a blank
    label; with nothing left to draw, the screen shows its empty state."""
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    from dqt.common.models import DQMetric, PipelineResult
    from dqt.common.storage import RunStore
    from dqt.ui.app import app

    db = tmp_path / "runs.db"
    store = RunStore(db_path=db)
    store.init_schema()
    store.save_run(
        PipelineResult(
            run_id="r1",
            connection_id="c",
            started_at=datetime(2026, 9, 1, 10, tzinfo=UTC),
            ended_at=datetime(2026, 9, 1, 10, 1, tzinfo=UTC),
            status="success",
            metrics=[
                DQMetric(
                    run_id="r1",
                    dimension="completeness",
                    metric_name=None,
                    score=0.8,
                    schema_name="main",
                    table_name="orders",
                    column_name=None,
                    value=0.8,
                    metadata={},
                )
            ],
        )
    )
    monkeypatch.setenv("DQT_STORE_PATH", str(db))

    html = TestClient(app).get("/ui/trends").text

    assert "empty" in html
