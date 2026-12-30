"""Statistical anomaly detection over stored metric history (parity DQT-14).

The monitoring facet so far answers "how far did this metric move since the
last run" (``monitor``) and "did it fall past a tolerance" (``drift_issues``).
That is a two-point view. A DBA with six months of history wants the
distributional view: is *today's* value out of family with the last fourteen
runs? That is what this module adds -- the parity task's ``G5 = 9`` half
against Deequ's ``MetricsRepository`` strategies and Elementary's training-
window z-score/seasonality, on 100% stdlib ``statistics`` (no scipy).

**The honesty rule is the load-bearing part.** Fewer than ``min_history_runs``
observations is *insufficient history*, not a verdict: zero issues are
emitted and the count is recorded (``anomaly_insufficient_history_count``),
because a verdict invented from two data points is worse than silence -- it
is a false alarm dressed as statistics. The same rule applies inside
``weekday_seasonal`` when a weekday has too few of its own runs.

**A spike must not blind the robust strategies.** One corrupted historical
observation widens a z-score's band (the mean and stdev both move), so a
genuine fall afterwards can slip under it. The median and the MAD barely
move: the spike test below proves ``mad`` still flags the fall the widened
``z_score`` band lets through.

Every number in these tests is hand-computed and was re-derived in a
scratch calculation before being written down -- a wrong seed has burned
this campaign before, and a RED that is a wrong test is worse than no test.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dqt.common.models import (
    AnomalyConfig,
    ConnectionConfig,
    DQIssue,
    DQMetric,
    DQPipelineConfig,
    PipelineResult,
)
from dqt.common.storage import RunStore
from dqt.sql.anomaly import (
    ewma_verdict,
    mad_verdict,
    relative_rate_verdict,
    weekday_seasonal_verdict,
    z_score_verdict,
)
from dqt.sql.monitoring import _judge_strategy, anomaly_issues
from dqt.sql.pipeline import DQTPipeline

# Monday=0 ... Saturday=5, Sunday=6 (Python's weekday()).
SATURDAY = 5
TUESDAY = 1


class TestZScoreVerdict:
    """mean +/- k * sample stdev, with the zero-variance guard.

    Baseline ``[0.9, 0.8, 0.9, 0.8, 0.9, 0.8]``: mean 0.85, sample stdev
    0.0548 (hand-computed: squared deviations 0.0025*3 + 0.0004*... sum
    0.015, /5 -> 0.003 -> sqrt = 0.0548), k=2 band 0.1095, lower edge
    0.7405.
    """

    def test_a_fall_past_the_band_is_an_anomaly(self) -> None:
        verdict = z_score_verdict(
            [0.9, 0.8, 0.9, 0.8, 0.9, 0.8],
            0.5,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
        )
        assert verdict.anomaly is True
        assert verdict.center == pytest.approx(0.85)
        assert verdict.threshold == pytest.approx(0.1095, abs=1e-4)

    def test_a_fall_inside_the_band_is_not(self) -> None:
        # Deviation 0.10 < band 0.1095: recorded nowhere, alerted nowhere.
        verdict = z_score_verdict(
            [0.9, 0.8, 0.9, 0.8, 0.9, 0.8],
            0.75,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
        )
        assert verdict.anomaly is False

    def test_rise_only_flags_the_upside(self) -> None:
        # Upper edge 0.9595; 1.2 is past it, 0.95 is not.
        rise = z_score_verdict(
            [0.9, 0.8, 0.9, 0.8, 0.9, 0.8],
            1.2,
            k=2.0,
            tolerance=0.0,
            direction="rise_only",
        )
        assert rise.anomaly is True
        inside = z_score_verdict(
            [0.9, 0.8, 0.9, 0.8, 0.9, 0.8],
            0.95,
            k=2.0,
            tolerance=0.0,
            direction="rise_only",
        )
        assert inside.anomaly is False

    def test_fall_only_never_flags_a_rise(self) -> None:
        # The default for scores in [0, 1]: cleaner data never alerts.
        verdict = z_score_verdict(
            [0.9, 0.8, 0.9, 0.8, 0.9, 0.8],
            1.2,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
        )
        assert verdict.anomaly is False

    def test_zero_variance_flags_any_move_past_tolerance(self) -> None:
        flat = [0.9] * 6
        no_move = z_score_verdict(flat, 0.9, k=2.0, tolerance=0.0, direction="fall_only")
        assert no_move.anomaly is False
        assert no_move.reason == "zero-variance tolerance"
        moved = z_score_verdict(flat, 0.5, k=2.0, tolerance=0.0, direction="fall_only")
        assert moved.anomaly is True

    def test_zero_variance_respects_a_positive_tolerance(self) -> None:
        verdict = z_score_verdict([0.9] * 6, 0.88, k=2.0, tolerance=0.05, direction="fall_only")
        # Deviation 0.02 is inside the tolerance: not an anomaly.
        assert verdict.anomaly is False

    def test_a_single_point_has_no_band(self) -> None:
        verdict = z_score_verdict([0.9], 0.5, k=2.0, tolerance=0.0, direction="fall_only")
        assert verdict.anomaly is False
        assert verdict.reason == "insufficient_points"


class TestInsufficientPointsGuards:
    """Every spread strategy refuses a baseline too short to have a band."""

    def test_mad_with_one_point(self) -> None:
        verdict = mad_verdict([1.0], 0.5, k=2.0, tolerance=0.0, direction="fall_only")
        assert verdict.anomaly is False
        assert verdict.reason == "insufficient_points"

    def test_ewma_with_one_point(self) -> None:
        verdict = ewma_verdict([1.0], 0.5, k=2.0, alpha=0.3, tolerance=0.0, direction="fall_only")
        assert verdict.anomaly is False
        assert verdict.reason == "insufficient_points"

    def test_relative_rate_with_no_history(self) -> None:
        verdict = relative_rate_verdict([], 0.5, k=2.0, direction="fall_only")
        assert verdict.anomaly is False
        assert verdict.reason == "insufficient_points"


class TestMadVerdict:
    """median +/- k * 1.4826 * MAD -- the robust sibling of z_score."""

    def test_a_single_corrupted_spike_blinds_z_but_not_mad(self) -> None:
        # History: six runs at 1.0, then one corrupted run at 5.0. Current
        # falls to 0.9. z: mean 1.571, stdev 1.512, k=3 lower edge -2.964 --
        # the spike widened the band so far the fall slips under it.
        # mad: median 1.0, MAD 0 -> zero-spread guard -> deviation 0.1 > 0
        # flags it. The robust strategy still sees the fall.
        history = [1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 5.0]
        z = z_score_verdict(history, 0.9, k=3.0, tolerance=0.0, direction="fall_only")
        mad = mad_verdict(history, 0.9, k=3.0, tolerance=0.0, direction="fall_only")
        assert z.anomaly is False
        assert mad.anomaly is True
        assert mad.center == pytest.approx(1.0)

    def test_a_mad_band_with_real_spread(self) -> None:
        # [10, 11, 10, 11, 10, 11]: median 10.5, |x - median| = [0.5]*6,
        # MAD 0.5, scale 1.4826*0.5 = 0.7413, k=2 band 1.4826. Lower edge
        # 10.5 - 1.4826 = 9.0174. Current 8.5: deviation 2.0 > band -> flag.
        verdict = mad_verdict(
            [10.0, 11.0, 10.0, 11.0, 10.0, 11.0],
            8.5,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
        )
        assert verdict.anomaly is True
        assert verdict.center == pytest.approx(10.5)
        assert verdict.threshold == pytest.approx(1.4826, abs=1e-4)

    def test_zero_variance_mad_uses_the_tolerance(self) -> None:
        verdict = mad_verdict([2.0] * 4, 1.0, k=2.0, tolerance=0.0, direction="fall_only")
        assert verdict.anomaly is True
        assert verdict.reason == "zero-variance tolerance"


class TestEwmaVerdict:
    """Exponentially weighted moving average center, stdev-scaled band."""

    def test_constant_history_centers_on_its_value(self) -> None:
        verdict = ewma_verdict(
            [10.0, 10.0, 10.0, 10.0],
            8.0,
            k=2.0,
            alpha=0.3,
            tolerance=0.0,
            direction="fall_only",
        )
        # EWMA of a constant series is the constant itself, however alpha
        # is set: 0.3*10 + 0.7*10 = 10, every step.
        assert verdict.center == pytest.approx(10.0)
        assert verdict.anomaly is True  # stdev 0 -> tolerance guard, dev 2 > 0

    def test_the_ewma_tracks_recent_values_more_than_the_mean(self) -> None:
        # [10, 10, 10, 4] with alpha 0.3: 10 -> 10 -> 10 -> 0.3*4+0.7*10
        # = 8.2. The plain mean would be 8.5; the EWMA sits closer to the
        # older, heavier weight.
        verdict = ewma_verdict(
            [10.0, 10.0, 10.0, 4.0],
            8.2,
            k=2.0,
            alpha=0.3,
            tolerance=0.0,
            direction="fall_only",
        )
        assert verdict.center == pytest.approx(8.2)


class TestRelativeRateVerdict:
    """|x_t - x_{t-1}| / max(|x_{t-1}|, eps), read k as the relative bound."""

    def test_a_ten_x_rise_over_the_previous_run(self) -> None:
        verdict = relative_rate_verdict([100.0, 100.0], 1000.0, k=3.0, direction="both")
        # rate = 900/100 = 9.0 > 3 -> anomaly.
        assert verdict.anomaly is True
        assert verdict.center == pytest.approx(100.0)

    def test_a_small_change_is_not(self) -> None:
        verdict = relative_rate_verdict([100.0, 100.0], 105.0, k=3.0, direction="both")
        assert verdict.anomaly is False

    def test_fall_only_ignores_rises(self) -> None:
        verdict = relative_rate_verdict([100.0, 100.0], 1000.0, k=3.0, direction="fall_only")
        assert verdict.anomaly is False

    def test_a_zero_previous_value_uses_eps_not_a_crash(self) -> None:
        # prev 0 -> denominator eps, so any rise is enormous: flagged, not
        # ZeroDivisionError.
        verdict = relative_rate_verdict([0.0, 0.0], 5.0, k=3.0, direction="rise_only")
        assert verdict.anomaly is True


class TestWeekdaySeasonalVerdict:
    """Compare against the runs of the *same weekday*.

    A weekend dip is normal; the same dip on a Tuesday is not. The judge
    filters the baseline to the current run's weekday and needs at least
    ``min_history_runs`` of *that* weekday, or stays silent.
    """

    def test_a_weekend_drop_matches_its_own_weekday_and_passes(self) -> None:
        # Saturday runs hover near 30 (the weekend dip); Tuesday runs near
        # 100. Saturday's current value of 30 is in family with Saturdays.
        baseline = [
            (SATURDAY, 30.0),
            (SATURDAY, 32.0),
            (SATURDAY, 31.0),
            (SATURDAY, 29.0),
            (TUESDAY, 100.0),
            (TUESDAY, 102.0),
            (TUESDAY, 98.0),
            (TUESDAY, 101.0),
            (TUESDAY, 100.0),
        ]
        verdict = weekday_seasonal_verdict(
            baseline,
            30.0,
            SATURDAY,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
            min_history_runs=3,
        )
        assert verdict.anomaly is False

    def test_a_tuesday_drop_is_anomalous_against_tuesdays(self) -> None:
        baseline = [
            (SATURDAY, 30.0),
            (SATURDAY, 32.0),
            (SATURDAY, 31.0),
            (SATURDAY, 29.0),
            (TUESDAY, 100.0),
            (TUESDAY, 102.0),
            (TUESDAY, 98.0),
            (TUESDAY, 101.0),
            (TUESDAY, 100.0),
        ]
        verdict = weekday_seasonal_verdict(
            baseline,
            40.0,
            TUESDAY,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
            min_history_runs=3,
        )
        # Tuesday mean 100.2, stdev 1.483, k=2 band 2.966; deviation 60.2.
        assert verdict.anomaly is True

    def test_too_few_runs_of_that_weekday_stays_silent(self) -> None:
        baseline = [(SATURDAY, 30.0), (TUESDAY, 100.0), (TUESDAY, 102.0)]
        verdict = weekday_seasonal_verdict(
            baseline,
            40.0,
            TUESDAY,
            k=2.0,
            tolerance=0.0,
            direction="fall_only",
            min_history_runs=3,
        )
        assert verdict.anomaly is False
        assert verdict.reason == "insufficient_weekday_history"


def _metric(
    *,
    dimension: str | None = None,
    metric_name: str | None = None,
    column_name: str | None = "c",
    table_name: str | None = "t",
    schema_name: str | None = "main",
    score: float = 1.0,
    value: float | None = None,
    metadata: dict[str, Any] | None = None,
) -> DQMetric:
    """Build one DQMetric for the monitoring-layer tests."""
    return DQMetric(
        run_id="run-current",
        score=score,
        dimension=dimension,  # type: ignore[arg-type]
        metric_name=metric_name,
        schema_name=schema_name,
        table_name=table_name,
        column_name=column_name,
        value=value,
        metadata=metadata or {},
    )


def _seed_store(
    path: Path,
    scores: list[float],
    *,
    metric_name: str | None = None,
    values: list[float] | None = None,
    day_step: int = 1,
) -> RunStore:
    """Seed a store with past runs carrying one metric's observations.

    Args:
        path: The store file.
        scores: The past runs' scores (oldest first when scores are used).
            Values ride alongside when given.
        metric_name: Set for a measurement series (e.g. row_count).
        values: The past runs' values (oldest first).
        day_step: Days between successive seeded runs; 7 puts every run on
            the same weekday, which the ``weekday_seasonal`` tests rely on.

    Returns:
        The initialised store.

    Example:
        store = _seed_store(tmp_path / "runs.db", [0.9, 0.9, 0.9])
    """
    store = RunStore(db_path=path)
    store.init_schema()
    moment = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    from datetime import timedelta

    for index in range(len(scores)):
        started = moment + timedelta(days=index * day_step)
        result = PipelineResult(
            run_id=f"run-past-{index}",
            connection_id="c1",
            started_at=started,
            ended_at=started,
            status="success",
            metrics=[
                DQMetric(
                    run_id=f"run-past-{index}",
                    score=scores[index],
                    dimension=None if metric_name else "completeness",  # type: ignore[arg-type]
                    metric_name=metric_name,
                    schema_name="main",
                    table_name="t",
                    column_name=None if metric_name else "c",
                    value=values[index] if values else None,
                )
            ],
        )
        store.save_run(result)
    return store


class TestAnomalyIssues:
    """The store-wired monitoring layer: history in, issues out."""

    def test_a_fall_against_stable_history_raises_a_warning_issue(self, tmp_path: Path) -> None:
        store = _seed_store(tmp_path / "runs.db", [0.9, 0.9, 0.9, 0.9, 0.9])
        current = _metric(dimension="completeness", score=0.5)
        config = AnomalyConfig(strategy="z_score", min_history_runs=5)

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [current],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert len(issues) == 1
        assert isinstance(issues[0], DQIssue)
        assert issues[0].dimension == "completeness"
        assert issues[0].severity == "warning"
        assert issues[0].column_name == "c"
        assert "z_score" in issues[0].message
        assert summary["anomalies"] == 1
        assert summary["checked"] == 1
        assert summary["insufficient_history"] == 0

    def test_too_few_runs_is_silence_plus_a_count(self, tmp_path: Path) -> None:
        # Two past runs, min_history_runs=5: no verdict, and the count that
        # explains the silence is recorded, not invented.
        store = _seed_store(tmp_path / "runs.db", [0.9, 0.9])
        current = _metric(dimension="completeness", score=0.5)
        config = AnomalyConfig(strategy="z_score", min_history_runs=5)

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [current],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert issues == []
        assert summary["insufficient_history"] == 1
        assert summary["checked"] == 1

    def test_row_count_anomalies_are_detected_without_a_fake_dimension(
        self, tmp_path: Path
    ) -> None:
        # A 10x duplicate load: constant history at 100 rows, current 1000.
        # fall_only would miss a rise -- that is why volume wants "both".
        # The anomaly is real, but DQIssue.dimension is the closed six-set
        # (DB-enforced) and none of them names a volume spike, so the verdict
        # rides on the metric's metadata instead of a dishonest issue.
        store = _seed_store(
            tmp_path / "runs.db",
            [1.0] * 5,
            metric_name="row_count",
            values=[100.0] * 5,
        )
        current = _metric(
            dimension=None,
            metric_name="row_count",
            column_name=None,
            score=1.0,
            value=1000.0,
        )
        config = AnomalyConfig(strategy="z_score", min_history_runs=5, direction="both")

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [current],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert issues == []
        assert summary["anomalies"] == 1
        assert current.metadata.get("anomaly", {}).get("detected") is True

    def test_rollups_are_never_monitored(self, tmp_path: Path) -> None:
        # A table/run rollup carries the same (dimension, table) as the
        # column metrics under it; monitoring it too would double-count and
        # collide with the column series' identity.
        store = _seed_store(tmp_path / "runs.db", [0.9] * 5)
        rollup = _metric(
            dimension="completeness",
            column_name=None,
            score=0.9,
            metadata={"scope": "table", "rolled_up_from": 3},
        )
        config = AnomalyConfig(strategy="z_score", min_history_runs=5)

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [rollup],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert issues == []
        assert summary["checked"] == 0

    @pytest.mark.parametrize(
        ("strategy", "scores", "current", "direction"),
        [
            # mad: a flat history has MAD 0 -> the tolerance guard flags the
            # fall. ewma: same zero-spread guard. relative_rate: prev 0.9,
            # current 10 -> rate ~10 > k=3 under "both".
            ("mad", [0.9, 0.9, 0.9, 0.9, 0.9], 0.5, "fall_only"),
            ("ewma", [0.9, 0.9, 0.9, 0.9, 0.9], 0.5, "fall_only"),
            ("relative_rate", [0.9, 0.9], 10.0, "both"),
        ],
    )
    def test_each_strategy_reaches_its_judge_through_the_store(
        self,
        tmp_path: Path,
        strategy: str,
        scores: list[float],
        current: float,
        direction: str,
    ) -> None:
        store = _seed_store(tmp_path / "runs.db", scores)
        metric = _metric(dimension="completeness", score=current)
        config = AnomalyConfig(
            strategy=strategy,  # type: ignore[arg-type]
            min_history_runs=len(scores),
            direction=direction,  # type: ignore[arg-type]
        )

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [metric],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert summary["anomalies"] == 1
        assert len(issues) == 1
        assert issues[0].evidence["strategy"] == strategy

    def test_an_unknown_strategy_is_loud(self) -> None:
        # Unreachable through the validated Literal model; loud for a
        # hand-built one rather than silently returning no verdict.
        config = AnomalyConfig(strategy="z_score")
        with pytest.raises(ValueError, match="Unknown anomaly strategy"):
            _judge_strategy("bogus", [1.0, 2.0], 3.0, config)

    def test_a_metric_with_no_value_is_skipped(self, tmp_path: Path) -> None:
        # A row_count measurement whose value never arrived is skipped, not
        # judged as zero: absent is not a number to compare.
        store = _seed_store(
            tmp_path / "runs.db",
            [1.0] * 5,
            metric_name="row_count",
            values=[100.0] * 5,
        )
        metric = _metric(
            dimension=None,
            metric_name="row_count",
            column_name=None,
            score=1.0,
            value=None,
        )
        config = AnomalyConfig(strategy="z_score", min_history_runs=5, direction="both")

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [metric],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert issues == []
        assert summary["checked"] == 0

    def test_weekday_seasonal_anomaly_against_its_own_weekday(self, tmp_path: Path) -> None:
        # Five runs a week apart all land on the same weekday (day_step=7),
        # flat at 0.9. The current run -- also on that weekday -- falls to
        # 0.5: compared against its own weekday's stable history, an anomaly.
        from datetime import timedelta

        store = _seed_store(tmp_path / "runs.db", [0.9] * 5, day_step=7)
        moment = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        current = _metric(dimension="completeness", score=0.5)
        config = AnomalyConfig(
            strategy="weekday_seasonal",
            min_history_runs=3,
        )

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [current],
            run_started_at=moment + timedelta(days=35),
        )

        assert summary["anomalies"] == 1
        assert len(issues) == 1
        assert issues[0].evidence["strategy"] == "weekday_seasonal"

    def test_weekday_seasonal_too_few_of_that_weekday_is_silent(self, tmp_path: Path) -> None:
        # Five consecutive runs span five weekdays; the current run's weekday
        # has only one of them. Fewer than min_history_runs of *that* weekday
        # is silence -- the global history is long, the weekday's is not.
        from datetime import timedelta

        store = _seed_store(tmp_path / "runs.db", [0.9] * 5, day_step=1)
        moment = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        current = _metric(dimension="completeness", score=0.5)
        config = AnomalyConfig(
            strategy="weekday_seasonal",
            min_history_runs=3,
        )

        issues, summary = anomaly_issues(
            store,
            config,
            "run-current",
            [current],
            run_started_at=moment + timedelta(days=35),
        )

        assert issues == []
        assert summary["insufficient_history"] == 1
        assert summary["anomalies"] == 0

    def test_persian_names_survive_into_the_issue(self, tmp_path: Path) -> None:
        # AGENTS.md: Persian is a first-class target. A metric scoped to a
        # Persian table/column carries those names into the issue verbatim.
        from datetime import timedelta

        persian_store = RunStore(db_path=tmp_path / "runs.db")
        persian_store.init_schema()
        moment = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        for index in range(5):
            started = moment + timedelta(days=index)
            persian_store.save_run(
                PipelineResult(
                    run_id=f"run-fa-{index}",
                    connection_id="c1",
                    started_at=started,
                    ended_at=started,
                    status="success",
                    metrics=[
                        DQMetric(
                            run_id=f"run-fa-{index}",
                            dimension="completeness",
                            score=0.9,
                            schema_name="main",
                            table_name="مشتریان",
                            column_name="ایمیل",
                        )
                    ],
                )
            )
        current = _metric(
            dimension="completeness",
            score=0.5,
            table_name="مشتریان",
            column_name="ایمیل",
        )
        config = AnomalyConfig(strategy="z_score", min_history_runs=5)

        issues, _ = anomaly_issues(
            persian_store,
            config,
            "run-current",
            [current],
            run_started_at=datetime(2026, 12, 30, tzinfo=UTC),
        )

        assert len(issues) == 1
        assert "مشتریان" in issues[0].message
        assert "ایمیل" in issues[0].message


class TestAnomalyConfigValidation:
    def test_strategy_is_required(self) -> None:
        with pytest.raises(ValidationError):
            AnomalyConfig()  # type: ignore[call-arg]

    def test_defaults_are_the_documented_ones(self) -> None:
        config = AnomalyConfig(strategy="mad")
        assert config.k == 3.0
        assert config.tolerance == 0.0
        assert config.alpha == 0.3
        assert config.window_size == 14
        assert config.min_history_runs == 5
        assert config.direction == "fall_only"

    def test_bounds_are_enforced(self) -> None:
        with pytest.raises(ValidationError):
            AnomalyConfig(strategy="z_score", k=0.0)
        with pytest.raises(ValidationError):
            AnomalyConfig(strategy="z_score", min_history_runs=1)
        with pytest.raises(ValidationError):
            AnomalyConfig(strategy="z_score", alpha=1.5)


class TestPipelineWiring:
    """The engine runs inside ``DQTPipeline.run`` when configured."""

    def test_a_first_run_records_insufficient_history_not_a_verdict(
        self, make_sqlite_db: Any, tmp_path: Path
    ) -> None:
        db = make_sqlite_db("anomaly_first.db", _CLEAN_SQL)
        store_path = tmp_path / "runs.db"
        pipeline = DQTPipeline(
            ConnectionConfig(id="c1", dsn=f"sqlite:///{db}"),
            DQPipelineConfig(
                connection_id="c1",
                anomaly=AnomalyConfig(strategy="z_score", min_history_runs=3),
            ),
            store_path=store_path,
            report_dir=tmp_path,
        )

        result, _ = pipeline.run()

        names = [m.metric_name for m in result.metrics]
        assert "anomaly_insufficient_history_count" in names
        summary_metric = next(
            m for m in result.metrics if m.metric_name == "anomaly_insufficient_history_count"
        )
        # One completeness series, one past-observation deficit... the count
        # is >= 1 because this is the first run ever.
        assert summary_metric.value is not None and summary_metric.value >= 1

    def test_three_stable_runs_then_a_degraded_run_flags_the_anomaly(
        self, make_sqlite_db: Any, tmp_path: Path
    ) -> None:
        # Three CLEAN runs establish a flat 1.0 history; the fourth sees the
        # degraded table (completeness 0.25). Zero-variance history + a fall
        # past the tolerance -> one anomaly issue on the fourth run.
        store_path = tmp_path / "runs.db"
        for index in range(3):
            clean_db = make_sqlite_db(f"anomaly_clean_{index}.db", _CLEAN_SQL)
            pipeline = DQTPipeline(
                ConnectionConfig(id="c1", dsn=f"sqlite:///{clean_db}"),
                DQPipelineConfig(
                    connection_id="c1",
                    anomaly=AnomalyConfig(strategy="z_score", min_history_runs=3, k=2.0),
                ),
                store_path=store_path,
                report_dir=tmp_path,
            )
            pipeline.run()

        degraded_db = make_sqlite_db("anomaly_degraded.db", _DEGRADED_SQL)
        final = DQTPipeline(
            ConnectionConfig(id="c1", dsn=f"sqlite:///{degraded_db}"),
            DQPipelineConfig(
                connection_id="c1",
                anomaly=AnomalyConfig(strategy="z_score", min_history_runs=3, k=2.0),
            ),
            store_path=store_path,
            report_dir=tmp_path,
        )
        result, _ = final.run()

        anomaly_issues = [
            issue
            for issue in result.issues
            if "z_score" in issue.message and issue.dimension == "completeness"
        ]
        assert len(anomaly_issues) == 1
        assert anomaly_issues[0].column_name == "email"
        assert anomaly_issues[0].severity == "warning"


_CLEAN_SQL = """
    CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT);
    INSERT INTO people (id, email) VALUES (1, 'a@x.com'), (2, 'b@x.com'),
                                          (3, 'c@x.com'), (4, 'd@x.com');
"""

# Hand-derived (the drift test's own seed): one non-NULL of four rows ->
# completeness 0.25 against a flat 1.0 history.
_DEGRADED_SQL = """
    CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT);
    INSERT INTO people (id, email) VALUES (1, 'a@x.com'), (2, NULL),
                                          (3, NULL), (4, NULL);
"""
