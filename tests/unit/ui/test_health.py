"""Tests for the JSON health endpoint and its helpers.

Two layers live behind ``/health/ready``: the pure contract helpers in
``dqt.ui.health`` (duration strings, worst-status folding, timestamp ages)
and the store-backed report assembly in ``dqt.ui.api``.  The contract is a
machine one -- the monitoring agent parses the JSON whether the response is
200 or 503 -- so the tests pin the exact shapes the contract publishes: the
envelope fields, the ``HH:MM:SS.fffffff`` duration strings, and the three
status strings.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dqt.common.models import DQMetric, PipelineResult
from dqt.common.storage import RunStore
from dqt.ui.api import get_health_report
from dqt.ui.health import (
    DEGRADED,
    HEALTHY,
    UNHEALTHY,
    age_hours,
    format_duration,
    parse_started_at,
    worst_status,
)

_NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


def _result(run_id: str, started: datetime, status: str = "success") -> PipelineResult:
    """A minimal run result for health-report tests.

    Args:
        run_id: The run's identity.
        started: When the run started, aware UTC.
        status: The run's status.

    Returns:
        A PipelineResult with just enough fields to store.

    Example:
        result = _result("run-1", _NOW)
    """
    return PipelineResult(
        run_id=run_id,
        connection_id="conn-a",
        started_at=started,
        ended_at=started,
        status=status,
    )


def _rollup(dimension: str, score: float) -> DQMetric:
    """A run-level dimension rollup, as ``roll_up_dimension_scores`` emits."""
    return DQMetric(
        run_id="run-1",
        dimension=dimension,
        score=score,
        metadata={"scope": "run", "rolled_up_from": 3},
    )


@pytest.fixture
def store_env(tmp_path: Path) -> tuple[RunStore, Path]:
    """An initialised store and the file it lives in.

    Returns:
        ``(store, database_path)`` -- the path is returned because the store
        keeps it private, and the report publishes it as the checked target.

    Example:
        store, database = store_env
    """
    database = tmp_path / "runs.db"
    instance = RunStore(db_path=database)
    instance.init_schema()
    return instance, database


class TestFormatDuration:
    """The contract's duration string: HH:MM:SS with up to seven decimals."""

    def test_milliseconds_carry_seven_fractional_digits(self) -> None:
        assert format_duration(0.012) == "00:00:00.0120000"

    def test_whole_seconds_stay_exact(self) -> None:
        assert format_duration(3.0) == "00:00:03.0000000"

    def test_an_hour_does_not_wrap_into_days(self) -> None:
        assert format_duration(3600.0) == "01:00:00.0000000"

    def test_hours_beyond_a_day_stay_in_hours(self) -> None:
        assert format_duration(90061.5) == "25:01:01.5000000"

    def test_precision_goes_down_to_a_tenth_of_a_microsecond(self) -> None:
        """Seven fractional digits reach 10^-7 s; the eighth place rounds."""
        assert format_duration(0.0000004) == "00:00:00.0000004"
        assert format_duration(0.0123456789) == "00:00:00.0123457"

    def test_zero_is_a_valid_duration(self) -> None:
        assert format_duration(0.0) == "00:00:00.0000000"


class TestWorstStatus:
    """The envelope status is the worst of the checks it includes."""

    def test_all_healthy_is_healthy(self) -> None:
        assert worst_status([HEALTHY, HEALTHY]) == HEALTHY

    def test_degraded_beats_healthy(self) -> None:
        assert worst_status([HEALTHY, DEGRADED, HEALTHY]) == DEGRADED

    def test_unhealthy_beats_everything(self) -> None:
        assert worst_status([HEALTHY, DEGRADED, UNHEALTHY]) == UNHEALTHY

    def test_order_does_not_matter(self) -> None:
        assert worst_status([UNHEALTHY, HEALTHY, DEGRADED]) == UNHEALTHY

    def test_no_checks_is_vacuously_healthy(self) -> None:
        assert worst_status([]) == HEALTHY

    def test_an_unknown_status_is_treated_as_unhealthy(self) -> None:
        """Fail-safe: a status this module does not know is never healthy."""
        assert worst_status([HEALTHY, "Crispy"]) == UNHEALTHY


class TestParseStartedAt:
    """Stored timestamps come back as aware UTC datetimes."""

    def test_an_aware_timestamp_is_returned_as_it_stands(self) -> None:
        parsed = parse_started_at("2026-12-28T10:00:00+00:00")
        assert parsed == datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)

    def test_a_naive_timestamp_is_assumed_utc(self) -> None:
        """Storage writes aware UTC; a naive value is read as UTC, not local.

        Mixing an aware clock with a naive one raises TypeError mid-report,
        which is exactly the failure a health endpoint must not have.
        """
        parsed = parse_started_at("2026-12-28T10:00:00")
        assert parsed.tzinfo is UTC

    def test_garbage_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            parse_started_at("last tuesday")


class TestAgeHours:
    """Age is a plain float of hours between two aware instants."""

    def test_two_and_a_half_hours(self) -> None:
        started = datetime(2026, 12, 28, 9, 30, 0, tzinfo=UTC)
        assert age_hours(started, _NOW) == 2.5

    def test_a_future_start_reads_negative(self) -> None:
        """Clock skew is reported, not hidden; callers compare, they do not
        assume non-negative."""
        started = datetime(2026, 12, 28, 13, 0, 0, tzinfo=UTC)
        assert age_hours(started, _NOW) == -1.0


class TestHealthReportOnAHealthyStore:
    """The report a monitoring agent sees when everything is well."""

    def test_a_fresh_run_reports_healthy(self, store_env: tuple[RunStore, Path]) -> None:
        store, database = store_env
        store.save_run(_result("run-1", _NOW))

        report = get_health_report(database, max_age_hours=26.0, min_score=None, now=_NOW)

        assert report["status"] == HEALTHY
        assert set(report) == {"status", "totalDuration", "entries"}
        entries = report["entries"]
        assert set(entries) == {"run store", "latest run"}
        assert entries["run store"]["status"] == HEALTHY
        assert entries["latest run"]["status"] == HEALTHY
        assert entries["latest run"]["data"]["runId"] == "run-1"
        assert entries["run store"]["tags"] == ["ready", "db"]

    def test_every_entry_carries_the_contract_fields(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        store, database = store_env
        store.save_run(_result("run-1", _NOW))

        report = get_health_report(database, max_age_hours=26.0, min_score=None, now=_NOW)

        for entry in report["entries"].values():
            assert set(entry) == {"status", "duration", "description", "data", "tags"}
            assert entry["duration"].count(":") == 2
            assert len(entry["duration"].split(".")[1]) == 7

    def test_a_score_above_the_floor_keeps_the_report_healthy(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        store, database = store_env
        result = _result("run-1", _NOW)
        result.metrics = [_rollup("completeness", 0.95), _rollup("validity", 0.9)]
        store.save_run(result)

        report = get_health_report(database, max_age_hours=26.0, min_score=0.9, now=_NOW)

        assert report["status"] == HEALTHY
        floor = report["entries"]["score floor"]
        assert floor["status"] == HEALTHY
        assert floor["data"]["score"] == pytest.approx(0.925)
        assert floor["data"]["floor"] == 0.9

    def test_a_score_below_the_floor_degrades_without_failing(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        """A low score is a known limitation, not a dead service: the red
        channel for quality is alerts, the wall shows yellow."""
        store, database = store_env
        result = _result("run-1", _NOW)
        result.metrics = [_rollup("completeness", 0.5)]
        store.save_run(result)

        report = get_health_report(database, max_age_hours=26.0, min_score=0.9, now=_NOW)

        assert report["status"] == DEGRADED
        assert report["entries"]["score floor"]["status"] == DEGRADED


class TestHealthReportWhenThePipelineIsSilent:
    """The silent failure alerts cannot catch: the run never happened."""

    def test_no_runs_makes_the_latest_run_check_unhealthy(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        store, database = store_env

        report = get_health_report(database, max_age_hours=26.0, min_score=None, now=_NOW)

        assert report["status"] == UNHEALTHY
        latest = report["entries"]["latest run"]
        assert latest["status"] == UNHEALTHY
        assert "no runs" in latest["description"]

    def test_a_stale_run_makes_the_latest_run_check_unhealthy(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        store, database = store_env
        store.save_run(_result("run-1", _NOW))

        fresh = get_health_report(database, max_age_hours=26.0, min_score=None, now=_NOW)
        # The run is 27 hours old one day and three hours later; the window is
        # 26, so the same store turns from healthy to unhealthy with no change
        # to it -- staleness is a property of the clock, not the row.
        later = datetime(2026, 12, 29, 15, 0, 0, tzinfo=UTC)
        stale = get_health_report(database, max_age_hours=26.0, min_score=None, now=later)

        assert fresh["status"] == HEALTHY
        assert stale["status"] == UNHEALTHY
        assert "not running" in stale["entries"]["latest run"]["description"]

    def test_a_score_check_with_no_run_level_scores_is_unhealthy(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        store, database = store_env
        store.save_run(_result("run-1", _NOW))

        report = get_health_report(database, max_age_hours=26.0, min_score=0.9, now=_NOW)

        assert report["status"] == UNHEALTHY
        assert report["entries"]["score floor"]["status"] == UNHEALTHY

    def test_an_empty_store_with_a_floor_configured_skips_the_score_check(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        """The floor check runs against the newest run; with no run there is
        nothing to judge, so only the two base checks are published."""
        store, database = store_env

        report = get_health_report(database, max_age_hours=26.0, min_score=0.9, now=_NOW)

        assert set(report["entries"]) == {"run store", "latest run"}


class TestHealthReportWhenTheStoreIsBroken:
    """A store the process cannot read is the dependency failing."""

    def test_an_unreadable_store_is_unhealthy_with_a_safe_description(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken.db"
        broken.write_bytes(b"this is not a sqlite database")

        report = get_health_report(broken, max_age_hours=26.0, min_score=0.9, now=_NOW)

        assert report["status"] == UNHEALTHY
        store_entry = report["entries"]["run store"]
        assert store_entry["status"] == UNHEALTHY
        assert "run store" in store_entry["description"]
        # The dependency checks were not performed -- the report says only
        # what it actually checked.
        assert set(report["entries"]) == {"run store"}

    def test_a_corrupt_started_at_is_reported_not_crashed(
        self, store_env: tuple[RunStore, Path]
    ) -> None:
        store, database = store_env
        with sqlite3.connect(database) as conn:
            conn.execute(
                "INSERT INTO runs (run_id, connection_id, started_at, ended_at,"
                " status, dqt_version) VALUES (?, ?, ?, ?, ?, ?)",
                ("run-bad", "conn-a", "last tuesday", "last tuesday", "success", "1.17.0"),
            )
            conn.commit()

        report = get_health_report(database, max_age_hours=26.0, min_score=None, now=_NOW)

        assert report["status"] == UNHEALTHY
        assert "not a valid timestamp" in report["entries"]["latest run"]["description"]


class TestHealthReportEnvelope:
    """The envelope is the same shape whether the report is good or bad."""

    def test_total_duration_is_a_contract_string(self, store_env: tuple[RunStore, Path]) -> None:
        store, database = store_env
        store.save_run(_result("run-1", _NOW))

        report = get_health_report(database, max_age_hours=26.0, min_score=None, now=_NOW)

        total = report["totalDuration"]
        assert isinstance(total, str)
        assert total.count(":") == 2
        assert len(total.split(".")[1]) == 7

    def test_the_report_carries_no_credentials(self, store_env: tuple[RunStore, Path]) -> None:
        """The guide: publish the target, never credentials or secret query
        parameters. A local store path carries neither -- and this test keeps
        it that way if the data ever grows."""
        store, database = store_env
        store.save_run(_result("run-1", _NOW))

        report = get_health_report(database, max_age_hours=26.0, min_score=0.5, now=_NOW)

        blob = str(report).lower()
        assert "password" not in blob
        assert "token" not in blob
        assert "secret" not in blob
