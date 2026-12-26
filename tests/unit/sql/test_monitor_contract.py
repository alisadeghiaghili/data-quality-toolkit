"""The return contract of ``monitor()`` — S3516, proved by test.

``monitor()`` annotates metrics in place and returns them. Sonar's S3516
flags "a method that always returns the same value": returning the caller's
own list object makes the return value identical to the parameter every
call. The contract this file pins is the one the callers actually use
(``result.metrics = monitor(rolled, store=store)``): the returned list
carries the same annotated metric objects, and is not the input list —
so the return value says what it did, and a caller that ignores it still
sees the in-place annotation.
"""

from __future__ import annotations

from dqt.common.models import DQMetric
from dqt.sql.monitoring import monitor


def _metric(score: float = 0.5) -> DQMetric:
    return DQMetric(
        run_id="run-monitor-contract",
        dimension="completeness",
        score=score,
        schema_name="main",
        table_name="orders",
        column_name="email",
        value=2.0,
    )


class TestMonitorReturnContract:
    def test_without_a_store_it_returns_a_new_list_of_the_same_metrics(self) -> None:
        metrics = [_metric()]
        result = monitor(metrics, store=None)
        assert result == metrics
        assert result is not metrics
        assert result[0] is metrics[0]

    def test_with_a_store_it_annotates_and_returns_a_new_list(self) -> None:
        class _HistoryStore:
            def load_metric_history(self, **kwargs: object) -> list[dict[str, object]]:
                return [{"score": 0.8}]

        metrics = [_metric(0.5)]
        result = monitor(metrics, store=_HistoryStore())
        assert result is not metrics
        assert result[0] is metrics[0]
        assert metrics[0].metadata["previous_score"] == 0.8
        assert metrics[0].metadata["delta"] == -0.3
        assert result[0].metadata["delta"] == -0.3
