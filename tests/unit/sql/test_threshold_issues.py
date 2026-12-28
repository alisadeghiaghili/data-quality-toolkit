"""Unit tests for the metric_thresholds verdict: ``threshold_issues``.

``metric_thresholds`` sets a minimum acceptable score per dimension.  This is
the pure judgement that turns a run's rollup scores below those floors into
issues -- which the alerting layer (``dqt.alerts``) then carries to a webhook.
Tested here without a database or a store, the same way ``drift_issues`` is.
"""

from __future__ import annotations

from dqt.common.models import DQMetric
from dqt.sql.monitoring import threshold_issues


def _run_score(dimension: str, score: float) -> DQMetric:
    """A run-level rollup, as ``roll_up_dimension_scores`` emits it."""
    return DQMetric(
        run_id="run-1",
        dimension=dimension,
        score=score,
        metadata={"scope": "run", "rolled_up_from": 3},
    )


class TestThresholdIssues:
    """The verdict: which run-level scores fell below their floors."""

    def test_flags_a_run_score_below_its_minimum(self) -> None:
        issues = threshold_issues(
            [_run_score("completeness", 0.87)], {"completeness": 0.95}, "run-1"
        )
        assert len(issues) == 1
        assert issues[0].dimension == "completeness"
        assert issues[0].severity == "error"
        assert issues[0].evidence == {"score": 0.87, "threshold": 0.95}
        assert "0.870" in issues[0].message

    def test_silent_when_the_score_meets_the_minimum(self) -> None:
        """Meeting the floor is passing -- 0.95 against a 0.95 threshold is fine."""
        issues = threshold_issues(
            [_run_score("completeness", 0.95)], {"completeness": 0.95}, "run-1"
        )
        assert issues == []

    def test_silent_when_no_thresholds_are_configured(self) -> None:
        assert threshold_issues([_run_score("completeness", 0.1)], None, "run-1") == []
        assert threshold_issues([_run_score("completeness", 0.1)], {}, "run-1") == []

    def test_ignores_table_level_rollups(self) -> None:
        """The threshold is a run-level gate; one bad table is not this verdict."""
        table_rollup = DQMetric(
            run_id="run-1",
            dimension="completeness",
            score=0.5,
            schema_name="main",
            table_name="orders",
            metadata={"scope": "table", "rolled_up_from": 2},
        )
        assert threshold_issues([table_rollup], {"completeness": 0.95}, "run-1") == []

    def test_ignores_a_dimension_without_a_threshold(self) -> None:
        issues = threshold_issues([_run_score("validity", 0.5)], {"completeness": 0.95}, "run-1")
        assert issues == []

    def test_issue_id_is_stable_per_run_and_dimension(self) -> None:
        issues = threshold_issues(
            [_run_score("completeness", 0.5)], {"completeness": 0.95}, "run-1"
        )
        assert issues[0].issue_id == "run-1:completeness:threshold"
