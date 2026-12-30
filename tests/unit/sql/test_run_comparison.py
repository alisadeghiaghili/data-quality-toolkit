"""Run-to-run profile comparison (parity DQT-12, part B).

``compare_runs`` answers the question a DBA asks after a fix or a bad
deploy: *what changed between these two stored runs?* It reads the run
store -- never the live database -- and reports:

* schema additions and removals (tables and columns);
* row-count deltas per table;
* per-column completeness-score, null-count and distinct-count deltas plus
  min/max movement, for every column whose measurements changed;
* newly appeared versus resolved issues, keyed by what the issue *is*
  (rule, scope, dimension) rather than by the per-run issue id.

The bilingual HTML diff renderer mirrors the run report's discipline:
every reader-facing word comes from ``dqt.i18n``, and a Persian diff is
laid out right-to-left with its identifiers kept in reading order.

The seeds below are hand-counted. Base run ``run-base`` profiles
``main.customers`` at 100 rows with ``email`` (100 distinct, 0 null) and
``phone`` (90% complete, 10 null); target ``run-target`` profiles the same
table at 120 rows with ``email`` degraded to 50% (60 null, 60 distinct).
So the email column's deltas are score -0.5, null +60, distinct -40, and
``phone`` -- unchanged -- is reported nowhere.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dqt.cli import _cmd_diff_runs
from dqt.common.models import DQIssue, DQMetric, PipelineResult
from dqt.common.storage import RunStore
from dqt.sql.monitoring import RunDiff, compare_runs
from dqt.sql.reports import render_diff_html

_BASE_TIME = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)


def _row_count_metric(run_id: str, table: str, rows: int) -> DQMetric:
    """Build the table-level row-count measurement for one run."""
    return DQMetric(
        run_id=run_id,
        metric_name="row_count",
        score=1.0,
        schema_name="main",
        table_name=table,
        value=float(rows),
        metadata={},
    )


def _completeness_metric(
    run_id: str,
    table: str,
    column: str,
    *,
    score: float,
    null_count: int,
    row_count: int,
    distinct_count: int | None,
    min_value: Any = 1,
    max_value: Any = 100,
) -> DQMetric:
    """Build one column's completeness metric with the metadata the store keeps."""
    return DQMetric(
        run_id=run_id,
        dimension="completeness",
        score=score,
        schema_name="main",
        table_name=table,
        column_name=column,
        value=float(null_count),
        metadata={
            "null_count": null_count,
            "row_count": row_count,
            "min_value": min_value,
            "max_value": max_value,
            "mean_value": None,
            "distinct_count": distinct_count,
            "distinct_is_approximate": False,
        },
    )


def _issue(
    run_id: str,
    issue_id: str,
    rule: str,
    message: str,
    *,
    column: str = "email",
    severity: str = "error",
) -> DQIssue:
    """Build one stored issue row with a per-run id."""
    return DQIssue(
        issue_id=issue_id,
        run_id=run_id,
        dimension="completeness",
        severity=severity,
        message=message,
        schema_name="main",
        table_name="customers",
        column_name=column,
        rule_name=rule,
    )


def _base_result() -> PipelineResult:
    """The base run: customers at 100 rows, email pristine, phone 90%."""
    return PipelineResult(
        run_id="run-base",
        connection_id="c1",
        started_at=_BASE_TIME,
        ended_at=_BASE_TIME,
        status="success",
        metrics=[
            _row_count_metric("run-base", "customers", 100),
            _row_count_metric("run-base", "orders", 50),
            _completeness_metric(
                "run-base",
                "customers",
                "email",
                score=1.0,
                null_count=0,
                row_count=100,
                distinct_count=100,
            ),
            _completeness_metric(
                "run-base",
                "customers",
                "phone",
                score=0.9,
                null_count=10,
                row_count=100,
                distinct_count=80,
            ),
            _completeness_metric(
                "run-base",
                "customers",
                "fax",
                score=1.0,
                null_count=0,
                row_count=100,
                distinct_count=1,
            ),
        ],
        issues=[
            _issue(
                "run-base",
                "run-base-1",
                "stale_rule",
                "Old problem.",
                column="phone",
                severity="warning",
            ),
            _issue("run-base", "run-base-2", "email_format", "Format problem."),
        ],
    )


def _target_result() -> PipelineResult:
    """The target run: 120 rows, email degraded, new_col added, fax gone."""
    return PipelineResult(
        run_id="run-target",
        connection_id="c1",
        started_at=_BASE_TIME,
        ended_at=_BASE_TIME,
        status="success",
        metrics=[
            _row_count_metric("run-target", "customers", 120),
            _row_count_metric("run-target", "audit_log", 10),
            _completeness_metric(
                "run-target",
                "customers",
                "email",
                score=0.5,
                null_count=60,
                row_count=120,
                distinct_count=60,
            ),
            _completeness_metric(
                "run-target",
                "customers",
                "phone",
                score=0.9,
                null_count=10,
                row_count=120,
                distinct_count=80,
            ),
            _completeness_metric(
                "run-target",
                "customers",
                "new_col",
                score=1.0,
                null_count=0,
                row_count=120,
                distinct_count=120,
            ),
        ],
        issues=[
            _issue("run-target", "run-target-1", "not_null_email", "Sixty null emails."),
            _issue("run-target", "run-target-2", "email_format", "Format problem."),
        ],
    )


@pytest.fixture()
def store_path(tmp_path: Path) -> Path:
    """The store file's path, so CLI tests can name it without privates."""
    return tmp_path / "runs.db"


@pytest.fixture()
def store(store_path: Path) -> RunStore:
    """A run store holding the base and target runs."""
    s = RunStore(store_path)
    s.init_schema()
    s.save_run(_base_result())
    s.save_run(_target_result())
    return s


@pytest.fixture()
def diff(store: RunStore) -> RunDiff:
    """The diff between the two seeded runs."""
    return compare_runs(store, "run-base", "run-target")


class TestLoadRun:
    def test_load_run_returns_the_row(self, store: RunStore) -> None:
        row = store.load_run("run-base")
        assert row is not None
        assert row["run_id"] == "run-base"
        assert row["connection_id"] == "c1"

    def test_load_run_returns_none_for_an_unknown_run(self, store: RunStore) -> None:
        assert store.load_run("no-such-run") is None


class TestCompareRuns:
    def test_schema_changes_are_reported(self, diff: RunDiff) -> None:
        assert diff.tables_added == ["main.audit_log"]
        assert diff.tables_removed == ["main.orders"]
        assert diff.columns_added == ["main.customers.new_col"]
        assert diff.columns_removed == ["main.customers.fax"]

    def test_row_count_delta_is_signed(self, diff: RunDiff) -> None:
        assert diff.row_count_deltas == {"main.customers": 20}

    def test_degraded_completeness_is_reported(self, diff: RunDiff) -> None:
        email = [d for d in diff.column_deltas if d.column_name == "email"]
        assert len(email) == 1
        delta = email[0]
        assert delta.score_delta == pytest.approx(-0.5)
        assert delta.null_count_delta == 60
        assert delta.distinct_count_delta == -40
        # min/max did not move between the two runs.
        assert delta.min_value_base == delta.min_value_target == 1
        assert delta.max_value_base == delta.max_value_target == 100

    def test_unchanged_columns_are_reported_nowhere(self, diff: RunDiff) -> None:
        # phone is identical in both runs: no delta row for it.
        assert [d.column_name for d in diff.column_deltas] == ["email"]

    def test_new_and_resolved_issues_are_separated(self, diff: RunDiff) -> None:
        assert [i["rule_name"] for i in diff.new_issues] == ["not_null_email"]
        assert [i["rule_name"] for i in diff.resolved_issues] == ["stale_rule"]
        # email_format is in both runs: neither new nor resolved.
        rules = [i["rule_name"] for i in diff.new_issues + diff.resolved_issues]
        assert "email_format" not in rules

    def test_an_unknown_run_is_refused(self, store: RunStore) -> None:
        with pytest.raises(ValueError, match="base run 'no-such-run'"):
            compare_runs(store, "no-such-run", "run-target")
        with pytest.raises(ValueError, match="target run 'no-such-run'"):
            compare_runs(store, "run-base", "no-such-run")

    def test_identical_runs_diff_to_nothing(self, store: RunStore) -> None:
        same = compare_runs(store, "run-base", "run-base")
        assert same.tables_added == []
        assert same.tables_removed == []
        assert same.row_count_deltas == {}
        assert same.columns_added == []
        assert same.columns_removed == []
        assert same.column_deltas == []
        assert same.new_issues == []
        assert same.resolved_issues == []


class TestSparseAndMovedStats:
    """A quantity absent on one side is absent in the diff, never zero.

    The target run declines distinct counting (``distinct_count`` absent)
    and its minimum moved from 5 to 7. The delta row must carry ``None`` for
    the distinct count -- not 0, which would claim the column lost every
    distinct value -- and the min movement must show both values, because a
    min/max delta is not always a number.
    """

    def _sparse_store(self, tmp_path: Path) -> RunStore:
        base = PipelineResult(
            run_id="sparse-base",
            connection_id="c1",
            started_at=_BASE_TIME,
            ended_at=_BASE_TIME,
            status="success",
            metrics=[
                _row_count_metric("sparse-base", "t", 10),
                _completeness_metric(
                    "sparse-base",
                    "t",
                    "c",
                    score=0.8,
                    null_count=20,
                    row_count=100,
                    distinct_count=10,
                    min_value=5,
                    max_value=50,
                ),
            ],
        )
        target = PipelineResult(
            run_id="sparse-target",
            connection_id="c1",
            started_at=_BASE_TIME,
            ended_at=_BASE_TIME,
            status="success",
            metrics=[
                _row_count_metric("sparse-target", "t", 10),
                _completeness_metric(
                    "sparse-target",
                    "t",
                    "c",
                    score=0.8,
                    null_count=20,
                    row_count=100,
                    distinct_count=None,
                    min_value=7,
                    max_value=50,
                ),
            ],
        )
        s = RunStore(tmp_path / "sparse.db")
        s.init_schema()
        s.save_run(base)
        s.save_run(target)
        return s

    def test_absent_and_moved_quantities(self, tmp_path: Path) -> None:
        store = self._sparse_store(tmp_path)
        diff = compare_runs(store, "sparse-base", "sparse-target")

        assert len(diff.column_deltas) == 1
        delta = diff.column_deltas[0]
        # The declined distinct count is absent, not a -10 delta.
        assert delta.distinct_count_delta is None
        assert delta.null_count_delta == 0
        assert delta.score_delta == 0.0
        assert delta.min_value_base == 5
        assert delta.min_value_target == 7

    def test_renderer_shows_absent_as_dash_and_movement_as_arrow(self, tmp_path: Path) -> None:
        store = self._sparse_store(tmp_path)
        diff = compare_runs(store, "sparse-base", "sparse-target")
        page = render_diff_html(diff, "en")
        assert "—" in page
        assert "5 → 7" in page


class TestBilingualHtmlDiff:
    def test_english_diff_names_every_section(self, diff: RunDiff) -> None:
        page = render_diff_html(diff, "en")
        assert "Tables added" in page
        assert "Tables removed" in page
        assert "Column changes" in page
        assert "New issues" in page
        assert "Resolved issues" in page
        assert 'dir="rtl"' not in page

    def test_persian_diff_is_rtl_and_carries_persian_data(self, store: RunStore) -> None:
        persian_issue = _issue(
            "run-target",
            "run-target-3",
            "not_null_phone",
            "شصت مقدار نال در ستون تلفن.",
            column="phone",
        )
        result = _target_result()
        result.issues.append(persian_issue)
        store.save_run(result)

        diff = compare_runs(store, "run-base", "run-target")
        page = render_diff_html(diff, "fa")

        assert '<html lang="fa" dir="rtl">' in page
        assert "جدول‌های افزوده‌شده" in page
        assert "تغییرات ستون‌ها" in page
        # The Persian message is data: it survives rendering, not mangled.
        assert "شصت مقدار نال در ستون تلفن." in page

    def test_empty_sections_say_so_in_both_languages(self, store: RunStore) -> None:
        diff = compare_runs(store, "run-base", "run-base")
        en = render_diff_html(diff, "en")
        fa = render_diff_html(diff, "fa")
        assert "No new issues." in en
        assert "مسائل جدیدی نیست." in fa
        assert "No changes." in en
        assert "تغییری رخ نداده است." in fa


class TestDiffRunsCommand:
    def test_writes_the_html_and_exits_zero(
        self, store: RunStore, store_path: Path, tmp_path: Path
    ) -> None:
        out = tmp_path / "diff.html"
        code = _cmd_diff_runs(
            argparse.Namespace(
                store=str(store_path),
                base="run-base",
                target="run-target",
                language="en",
                output=str(out),
            )
        )
        assert code == 0
        html = out.read_text(encoding="utf-8")
        assert "Tables added" in html

    def test_prints_a_text_summary_without_output(
        self, store: RunStore, store_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = _cmd_diff_runs(
            argparse.Namespace(
                store=str(store_path),
                base="run-base",
                target="run-target",
                language="en",
                output=None,
            )
        )
        assert code == 0
        captured = capsys.readouterr()
        assert "Compare runs: run-base -> run-target" in captured.out
        assert "main.customers +20" in captured.out

    def test_unknown_run_exits_configuration_error(self, store: RunStore, store_path: Path) -> None:
        code = _cmd_diff_runs(
            argparse.Namespace(
                store=str(store_path),
                base="no-such-run",
                target="run-target",
                language="en",
                output=None,
            )
        )
        assert code == 3
