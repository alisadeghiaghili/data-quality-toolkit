"""
Unit tests for dqt.common.storage.RunStore.

Tests use an in-memory SQLite database (:memory:) so they are fast,
isolated, and leave no files on disk.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from dqt.common.models import (
    DQIssue,
    DQMetric,
    ExcludedTable,
    PipelineResult,
    RuleRunResult,
)
from dqt.common.storage import RunStore

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path: Path) -> RunStore:
    """Return an initialised RunStore backed by a temp SQLite file."""
    s = RunStore(tmp_path / "test.db")
    s.init_schema()
    return s


@pytest.fixture()
def simple_result() -> PipelineResult:
    """Return a minimal PipelineResult with one metric and one issue."""
    metric = DQMetric(
        run_id="run-001",
        dimension="completeness",
        score=0.95,
        table_name="customers",
        column_name="email",
        value=0.05,
        metadata={"threshold": 0.95},
    )
    issue = DQIssue(
        issue_id="iss-001",
        run_id="run-001",
        dimension="validity",
        severity="error",
        message="Invalid email addresses found.",
        evidence={"count": 42},
        table_name="customers",
        column_name="email",
        rule_name="email_format_check",
    )
    return PipelineResult(
        run_id="run-001",
        connection_id="pg-test",
        started_at=datetime(2026, 7, 3, 10, 0, 0, tzinfo=UTC),
        ended_at=datetime(2026, 7, 3, 10, 5, 0, tzinfo=UTC),
        status="success",
        metrics=[metric],
        issues=[issue],
    )


# ---------------------------------------------------------------------------
# init_schema
# ---------------------------------------------------------------------------


class TestInitSchema:
    def test_idempotent(self, store: RunStore) -> None:
        """Calling init_schema twice must not raise."""
        store.init_schema()  # second call

    def test_tables_exist(self, store: RunStore) -> None:
        """All three managed tables must exist after init_schema."""
        import sqlite3

        with sqlite3.connect(str(store._db_path)) as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert {"runs", "run_metrics", "run_issues"}.issubset(tables)


# ---------------------------------------------------------------------------
# save_run
# ---------------------------------------------------------------------------


class TestSaveRun:
    def test_saves_run_row(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        runs = store.load_runs()
        assert len(runs) == 1
        assert runs[0]["run_id"] == "run-001"
        assert runs[0]["connection_id"] == "pg-test"
        assert runs[0]["status"] == "success"

    def test_saves_metric_row(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        metrics = store.load_metrics("run-001")
        assert len(metrics) == 1
        m = metrics[0]
        assert m["dimension"] == "completeness"
        assert m["score"] == pytest.approx(0.95)
        assert m["table_name"] == "customers"
        assert m["metadata"] == {"threshold": 0.95}

    def test_saves_issue_row(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        issues = store.load_issues("run-001")
        assert len(issues) == 1
        i = issues[0]
        assert i["issue_id"] == "iss-001"
        assert i["severity"] == "error"
        assert i["evidence"] == {"count": 42}
        assert i["rule_name"] == "email_format_check"

    def test_saves_excluded_tables(self, store: RunStore) -> None:
        """save_run persists the excluded tables; load_excluded_tables reads them back."""
        result = PipelineResult(
            run_id="run-001",
            connection_id="pg-test",
            started_at=datetime(2026, 7, 3, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, 3, 10, 5, 0, tzinfo=UTC),
            status="success",
            excluded_tables=[
                ExcludedTable(
                    schema_name="main",
                    table_name="tmp_log",
                    reason="table 'tmp_log' matches exclude_tables",
                ),
            ],
        )
        store.save_run(result)
        excluded = store.load_excluded_tables("run-001")
        assert len(excluded) == 1
        assert excluded[0]["schema_name"] == "main"
        assert excluded[0]["table_name"] == "tmp_log"
        assert excluded[0]["reason"] == "table 'tmp_log' matches exclude_tables"

    def test_idempotent_on_duplicate_run_id(
        self, store: RunStore, simple_result: PipelineResult
    ) -> None:
        """Saving the same run twice must not raise or duplicate rows."""
        store.save_run(simple_result)
        store.save_run(simple_result)  # second call
        assert len(store.load_runs()) == 1
        assert len(store.load_metrics("run-001")) == 1
        assert len(store.load_issues("run-001")) == 1

    def test_metadata_holding_a_decimal_and_a_date_does_not_crash_the_save(
        self, store: RunStore
    ) -> None:
        """`NEW-AF`: defence in depth for a metadata producer that forgot to sanitise.

        ``dqt.sql.profiling`` now turns a raw driver value into a JSON-safe
        one before it ever reaches a ``DQMetric``, but ``_metric_row`` also
        serializes with ``default=str`` so that a *future* producer which
        skips that step degrades to a readable string instead of raising
        ``TypeError`` inside the one transaction that persists a completed
        run. This metadata is built directly, bypassing the profiler
        entirely, to prove the store's own defence rather than the
        profiler's.

        Hand-derived: ``str(Decimal("12.50")) == "12.50"`` and
        ``str(date(2024, 1, 2)) == "2024-01-02"`` -- both are what
        ``json.dumps(..., default=str)`` calls on a value it does not
        otherwise know how to encode.
        """
        metric = DQMetric(
            run_id="run-002",
            dimension="completeness",
            score=1.0,
            table_name="orders",
            column_name="amount",
            metadata={"min_value": Decimal("12.50"), "max_value": date(2024, 1, 2)},
        )
        result = PipelineResult(
            run_id="run-002",
            connection_id="pg-test",
            started_at=datetime(2026, 7, 3, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, 3, 10, 5, 0, tzinfo=UTC),
            status="success",
            metrics=[metric],
            issues=[],
        )

        store.save_run(result)

        metrics = store.load_metrics("run-002")
        assert metrics[0]["metadata"] == {"min_value": "12.50", "max_value": "2024-01-02"}

    def test_issue_evidence_holding_a_decimal_does_not_crash_the_save(
        self, store: RunStore
    ) -> None:
        """The NEW-AF defence, extended to the issue path.

        ``dqt.sql.rules`` coerces reconciliation evidence to JSON-safe
        values at the source (a PostgreSQL ``SUM(numeric)`` arrives as
        ``Decimal``), but ``_issue_row`` also serialises with ``default=str``
        so a *future* producer that skips that step degrades to a readable
        string instead of raising ``TypeError`` inside the one transaction
        that persists a completed run. The evidence is built directly,
        bypassing the rules engine, to prove the store's own defence.
        """
        issue = DQIssue(
            issue_id="iss-003",
            run_id="run-003",
            dimension="consistency",
            severity="error",
            message="Reconciliation mismatch.",
            evidence={"primary_value": Decimal("175.50"), "difference": Decimal("25.50")},
            table_name="orders",
            rule_name="orders_vs_snapshot",
        )
        result = PipelineResult(
            run_id="run-003",
            connection_id="pg-test",
            started_at=datetime(2026, 7, 3, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, 3, 10, 5, 0, tzinfo=UTC),
            status="success",
            issues=[issue],
        )

        store.save_run(result)

        issues = store.load_issues("run-003")
        assert issues[0]["evidence"] == {"primary_value": "175.50", "difference": "25.50"}

    def test_no_dsn_stored(self, store: RunStore, simple_result: PipelineResult) -> None:
        """Verify DSN is never written into the runs table."""
        store.save_run(simple_result)
        runs = store.load_runs()
        assert "dsn" not in runs[0]
        for v in runs[0].values():
            assert "://" not in str(v), "DSN-like string found in runs row"


# ---------------------------------------------------------------------------
# save_run constraint strictness (NEW-Y)
# ---------------------------------------------------------------------------


class TestFleetSummary:
    """The fleet view's data: one aggregated-health row per connection."""

    @staticmethod
    def _result(
        run_id: str, connection_id: str, day: int, status: str = "success"
    ) -> PipelineResult:
        """Build a minimal run result for fleet-aggregation tests."""
        return PipelineResult(
            run_id=run_id,
            connection_id=connection_id,
            started_at=datetime(2026, 7, day, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, day, 10, 5, 0, tzinfo=UTC),
            status=status,
        )

    def test_load_fleet_summary_aggregates_per_connection(self, store: RunStore) -> None:
        """One row per connection: counts + the latest run's status."""
        store.save_run(self._result("run-a1", "conn-a", 1))
        store.save_run(self._result("run-a2", "conn-a", 2))
        store.save_run(self._result("run-b1", "conn-b", 1, status="failed"))

        summary = store.load_fleet_summary()

        assert len(summary) == 2
        by_conn = {row["connection_id"]: row for row in summary}
        assert by_conn["conn-a"]["run_count"] == 2
        assert by_conn["conn-a"]["failed_count"] == 0
        assert by_conn["conn-a"]["latest_run_id"] == "run-a2"
        assert by_conn["conn-a"]["latest_status"] == "success"
        assert by_conn["conn-b"]["run_count"] == 1
        assert by_conn["conn-b"]["failed_count"] == 1
        assert by_conn["conn-b"]["latest_run_id"] == "run-b1"
        assert by_conn["conn-b"]["latest_status"] == "failed"

    def test_load_fleet_summary_is_empty_for_an_empty_store(self, store: RunStore) -> None:
        """No runs means no connections: an empty list, not an error."""
        assert store.load_fleet_summary() == []

    def test_load_fleet_summary_carries_the_latest_score(self, store: RunStore) -> None:
        """The fleet's score column: the newest run's mean run-level rollup."""
        result = self._result("run-a1", "conn-a", 1)
        result.metrics = [
            DQMetric(
                run_id="run-a1",
                dimension="completeness",
                score=0.8,
                metadata={"scope": "run", "rolled_up_from": 2},
            ),
            DQMetric(
                run_id="run-a1",
                dimension="validity",
                score=0.9,
                metadata={"scope": "run", "rolled_up_from": 2},
            ),
        ]
        store.save_run(result)

        summary = store.load_fleet_summary()

        assert summary[0]["latest_score"] == pytest.approx(0.85)

    def test_latest_score_is_none_without_run_level_rollups(self, store: RunStore) -> None:
        """A run that rolled nothing up has no score to show -- None, not 0."""
        store.save_run(self._result("run-a1", "conn-a", 1))

        summary = store.load_fleet_summary()

        assert summary[0]["latest_score"] is None


class TestDimensionScoreHistory:
    """The sparkline data: run-level rollups for the newest runs."""

    @staticmethod
    def _run_with_rollups(run_id: str, day: int, scores: dict[str, float]) -> PipelineResult:
        """A run whose metrics are run-scope rollups, as the pipeline stores them."""
        return PipelineResult(
            run_id=run_id,
            connection_id="conn-a",
            started_at=datetime(2026, 7, day, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, day, 10, 5, 0, tzinfo=UTC),
            status="success",
            metrics=[
                DQMetric(
                    run_id=run_id,
                    dimension=dimension,
                    score=score,
                    metadata={"scope": "run", "rolled_up_from": 3},
                )
                for dimension, score in scores.items()
            ],
        )

    def test_history_returns_oldest_first(self, store: RunStore) -> None:
        store.save_run(self._run_with_rollups("run-1", 1, {"completeness": 0.5}))
        store.save_run(self._run_with_rollups("run-2", 2, {"completeness": 0.9}))

        rows = store.load_dimension_score_history()

        assert [row["score"] for row in rows] == [0.5, 0.9]
        assert {row["dimension"] for row in rows} == {"completeness"}
        assert str(rows[0]["started_at"]).startswith("2026-07-01")

    def test_limit_picks_the_newest_runs(self, store: RunStore) -> None:
        for day in (1, 2, 3):
            store.save_run(self._run_with_rollups(f"run-{day}", day, {"validity": 0.5}))

        rows = store.load_dimension_score_history(limit=2)

        assert len(rows) == 2
        assert str(rows[0]["started_at"]).startswith("2026-07-02")

    def test_an_empty_store_has_no_history(self, store: RunStore) -> None:
        assert store.load_dimension_score_history() == []

    def test_column_level_scores_are_not_history(self, store: RunStore) -> None:
        """Only run-scope rollups feed the sparkline; a column score would
        make the line mean one column, not the run."""
        store.save_run(
            PipelineResult(
                run_id="run-1",
                connection_id="conn-a",
                started_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
                ended_at=datetime(2026, 7, 1, 10, 5, 0, tzinfo=UTC),
                status="success",
                metrics=[
                    DQMetric(
                        run_id="run-1",
                        dimension="completeness",
                        score=0.5,
                        schema_name="main",
                        table_name="t",
                        column_name="c",
                        metadata={},
                    )
                ],
            )
        )

        assert store.load_dimension_score_history() == []


class TestSearchEntities:
    """The search page's data: tables, rules and runs whose names match.

    Seeded through the real save path (a run with metrics, issues and rule
    results), so the search reads exactly what a pipeline run leaves behind.
    """

    @staticmethod
    def _seed_run(store: RunStore, run_id: str, day: int) -> None:
        """A run that profiled ``main.customers`` and flagged its email."""
        store.save_run(
            PipelineResult(
                run_id=run_id,
                connection_id="conn-a",
                started_at=datetime(2026, 7, day, 10, 0, 0, tzinfo=UTC),
                ended_at=datetime(2026, 7, day, 10, 5, 0, tzinfo=UTC),
                status="success",
                metrics=[
                    DQMetric(
                        run_id=run_id,
                        dimension="completeness",
                        score=0.9,
                        schema_name="main",
                        table_name="customers",
                        column_name="email",
                        metadata={},
                    ),
                ],
                issues=[
                    DQIssue(
                        issue_id=f"{run_id}:customers:email",
                        run_id=run_id,
                        dimension="completeness",
                        severity="error",
                        message="null email",
                        schema_name="main",
                        table_name="customers",
                        column_name="email",
                    ),
                ],
                rules_run=[
                    RuleRunResult(
                        run_id=run_id,
                        rule_name="not_null_email",
                        targets_checked=10,
                        targets_failed=1,
                        targets_error=0,
                    ),
                ],
            )
        )

    def test_a_table_matching_from_metrics_is_found_once(self, store: RunStore) -> None:
        """Metrics and issues both reference customers; DISTINCT folds the
        two sources into one result row."""
        self._seed_run(store, "run-1", 1)

        results = store.search_entities("custom")

        assert results["tables"] == [{"schema_name": "main", "table_name": "customers"}]

    def test_a_rule_name_matches(self, store: RunStore) -> None:
        self._seed_run(store, "run-1", 1)

        results = store.search_entities("not_null")

        assert results["rules"] == [{"rule_name": "not_null_email"}]
        assert results["tables"] == []

    def test_a_run_id_matches(self, store: RunStore) -> None:
        self._seed_run(store, "run-77", 1)

        results = store.search_entities("run-77")

        assert [row["run_id"] for row in results["runs"]] == ["run-77"]
        assert results["runs"][0]["status"] == "success"

    def test_like_metacharacters_are_matched_literally(self, store: RunStore) -> None:
        """A user typing ``%`` means the percent sign, not a wildcard: the
        pattern is escaped, so search behaves like search, not like SQL."""
        self._seed_run(store, "run-1", 1)

        results = store.search_entities("%")

        assert results == {"tables": [], "rules": [], "runs": []}

    def test_no_match_is_empty_everywhere(self, store: RunStore) -> None:
        self._seed_run(store, "run-1", 1)

        results = store.search_entities("zzz-nothing")

        assert results == {"tables": [], "rules": [], "runs": []}

    def test_an_empty_store_finds_nothing(self, store: RunStore) -> None:
        assert store.search_entities("anything") == {
            "tables": [],
            "rules": [],
            "runs": [],
        }


class TestTableHistory:
    """The dossier's backbone: the runs that profiled one table."""

    @staticmethod
    def _profile_run(
        store: RunStore, run_id: str, day: int, table: str, schema: str = "main"
    ) -> None:
        """A run whose only metric is one column of one table."""
        store.save_run(
            PipelineResult(
                run_id=run_id,
                connection_id="conn-a",
                started_at=datetime(2026, 7, day, 10, 0, 0, tzinfo=UTC),
                ended_at=datetime(2026, 7, day, 10, 5, 0, tzinfo=UTC),
                status="success",
                metrics=[
                    DQMetric(
                        run_id=run_id,
                        dimension="completeness",
                        score=0.9,
                        schema_name=schema,
                        table_name=table,
                        column_name="email",
                        metadata={},
                    ),
                ],
            )
        )

    def test_history_lists_the_runs_that_profiled_it(self, store: RunStore) -> None:
        self._profile_run(store, "run-1", 1, "customers")
        self._profile_run(store, "run-2", 2, "orders")
        self._profile_run(store, "run-3", 3, "customers")

        history = store.load_table_history("customers")

        # Newest first; the orders run is not in the list.
        assert [row["run_id"] for row in history] == ["run-3", "run-1"]

    def test_schema_narrows_the_history(self, store: RunStore) -> None:
        """Two schemas may hold the same table name; they are different
        tables and the dossier must not mix them."""
        self._profile_run(store, "run-main", 1, "customers", schema="main")
        self._profile_run(store, "run-arch", 2, "customers", schema="archive")

        history = store.load_table_history("customers", schema_name="archive")

        assert [row["run_id"] for row in history] == ["run-arch"]

    def test_a_table_never_profiled_has_no_history(self, store: RunStore) -> None:
        assert store.load_table_history("ghosts") == []

    def test_limit_caps_the_window(self, store: RunStore) -> None:
        for day in (1, 2, 3):
            self._profile_run(store, f"run-{day}", day, "customers")

        history = store.load_table_history("customers", limit=2)

        assert [row["run_id"] for row in history] == ["run-3", "run-2"]


class TestIssueGroups:
    """The aggregated view's feed: GROUP BY folds issues in the database."""

    @staticmethod
    def _run_with_issues(store: RunStore) -> None:
        """One run, three issues: two errors on orders.email, one warning on orders.phone."""
        store.save_run(
            PipelineResult(
                run_id="run-1",
                connection_id="conn-a",
                started_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
                ended_at=datetime(2026, 7, 1, 10, 5, 0, tzinfo=UTC),
                status="success",
                issues=[
                    DQIssue(
                        issue_id="i1",
                        run_id="run-1",
                        dimension="completeness",
                        severity="error",
                        message="null email",
                        schema_name="main",
                        table_name="orders",
                        column_name="email",
                    ),
                    DQIssue(
                        issue_id="i2",
                        run_id="run-1",
                        dimension="completeness",
                        severity="error",
                        message="also null",
                        schema_name="main",
                        table_name="orders",
                        column_name="email",
                    ),
                    DQIssue(
                        issue_id="i3",
                        run_id="run-1",
                        dimension="validity",
                        severity="warning",
                        message="bad phone",
                        schema_name="main",
                        table_name="orders",
                        column_name="phone",
                    ),
                ],
            )
        )

    def test_groups_fold_by_scope_and_severity(self, store: RunStore) -> None:
        self._run_with_issues(store)

        groups = store.load_issue_groups("run-1")

        assert len(groups) == 2
        by_dim = {str(group["dimension"]): group for group in groups}
        assert by_dim["completeness"]["issue_count"] == 2
        assert by_dim["validity"]["issue_count"] == 1

    def test_the_sample_message_is_deterministic(self, store: RunStore) -> None:
        """MIN(message) picks the lexicographically first -- an example, not
        a claim about which issue matters most."""
        self._run_with_issues(store)

        groups = store.load_issue_groups("run-1")

        by_dim = {str(group["dimension"]): group for group in groups}
        assert by_dim["completeness"]["sample_message"] == "also null"

    def test_an_empty_run_has_no_groups(self, store: RunStore) -> None:
        store.save_run(
            PipelineResult(
                run_id="run-1",
                connection_id="conn-a",
                started_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
                ended_at=datetime(2026, 7, 1, 10, 5, 0, tzinfo=UTC),
                status="success",
            )
        )

        assert store.load_issue_groups("run-1") == []


class TestConcurrentWriters:
    """The fleet runs several pipelines against one store at the same time.

    SQLite serialises writers; the question is whether a queued writer waits
    or dies. The default five-second busy handler is shorter than a realistic
    busy moment, so the store asks for thirty -- and these two tests pin that
    a waiter survives a lock longer than the default, and that simultaneous
    writers all land.
    """

    @staticmethod
    def _result(run_id: str) -> PipelineResult:
        return PipelineResult(
            run_id=run_id,
            connection_id="conn-a",
            started_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, 1, 10, 5, 0, tzinfo=UTC),
            status="success",
        )

    def test_a_writer_waits_out_a_locked_store_instead_of_failing(self, tmp_path: Path) -> None:
        """An open transaction holds the write lock; a concurrent fleet run's
        writer queues behind it instead of raising "database is locked"."""
        database = tmp_path / "locked.db"
        blocker = RunStore(db_path=database)
        blocker.init_schema()
        holder = sqlite3.connect(database)
        holder.execute("BEGIN")
        holder.execute(
            "INSERT INTO runs (run_id, connection_id, started_at, ended_at,"
            " status, dqt_version) VALUES (?, ?, ?, ?, ?, ?)",
            ("run-held", "conn-a", "2026-01-01", "2026-01-01", "success", "x"),
        )  # uncommitted: holds the write lock

        failures: list[Exception] = []

        def save() -> None:
            try:
                RunStore(db_path=database).save_run(self._result("run-waiter"))
            except Exception as exc:  # captured to assert on, not swallowed
                failures.append(exc)

        thread = threading.Thread(target=save)
        thread.start()
        time.sleep(6.0)  # longer than the default five-second busy handler
        holder.commit()
        thread.join(timeout=15)
        holder.close()

        assert failures == []
        loaded = {row["run_id"] for row in RunStore(db_path=database).load_runs(limit=10)}
        assert loaded == {"run-held", "run-waiter"}

    def test_simultaneous_writers_all_land(self, tmp_path: Path) -> None:
        """Four threads, released together by a barrier: every run lands."""
        database = tmp_path / "simultaneous.db"
        RunStore(db_path=database).init_schema()
        count = 4
        barrier = threading.Barrier(count)

        def save(run_id: str) -> None:
            barrier.wait()
            RunStore(db_path=database).save_run(self._result(run_id))

        threads = [threading.Thread(target=save, args=(f"run-{i}",)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        loaded = {row["run_id"] for row in RunStore(db_path=database).load_runs(limit=10)}
        assert loaded == {f"run-{i}" for i in range(count)}


class TestTableProbes:
    """The change gate's memory: one probe value per table per run."""

    @staticmethod
    def _run(run_id: str) -> PipelineResult:
        return PipelineResult(
            run_id=run_id,
            connection_id="conn-a",
            started_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, 1, 10, 5, 0, tzinfo=UTC),
            status="success",
        )

    def test_probes_round_trip(self, store: RunStore) -> None:
        store.save_run(self._run("run-1"))

        store.save_table_probes("run-1", {("", "customers"): "42", ("", "orders"): "7"})

        assert store.load_table_probes("run-1") == {
            ("", "customers"): "42",
            ("", "orders"): "7",
        }

    def test_a_run_without_probes_is_empty_not_an_error(self, store: RunStore) -> None:
        store.save_run(self._run("run-1"))

        assert store.load_table_probes("run-1") == {}


class TestSaveRunIsStrictAboutConstraints:
    """NEW-Y: a save the schema refuses raises — it never silently drops rows.

    ``save_run`` used to insert with ``INSERT OR IGNORE`` so re-saving a run
    stayed idempotent; the side effect was that constraint violations were
    ignored too — a ``DQIssue`` carrying an out-of-set dimension was dropped
    without a word and the run saved without it (BACKLOG NEW-Y, and the
    persistence half of NEW-Q). Measured SQLite semantics, not remembered
    ones: ``ON CONFLICT ... DO NOTHING`` resolves key conflicts — the
    idempotency the re-save tests pin — while CHECK and NOT NULL violations
    raise ``IntegrityError``. The failing save rolls back its transaction:
    a refused save persists nothing, not even the runs row inserted before
    the bad issue.
    """

    def _result_with_bad_issue(self, simple_result: PipelineResult) -> PipelineResult:
        """Return *simple_result* with one hand-built out-of-set-dimension issue.

        Args:
            simple_result: The valid fixture result to extend.

        Returns:
            A result whose issues carry one ``dimension="accuracy"`` entry —
            the exact value the stale 00-START-HERE documented, hand-built
            because the rules path now refuses it at load time.

        Example:
            result = self._result_with_bad_issue(simple_result)
        """
        bad = DQIssue(
            issue_id="iss-bad",
            run_id="run-001",
            dimension="accuracy",
            severity="error",
            message="Hand-built issue with an out-of-set dimension.",
            evidence={},
            table_name="customers",
            column_name="email",
            rule_name="never_persists",
        )
        return replace(simple_result, issues=[*simple_result.issues, bad])

    def test_an_issue_with_an_out_of_set_dimension_raises(
        self, store: RunStore, simple_result: PipelineResult
    ) -> None:
        """The row the CHECK refuses must surface, not disappear."""
        result = self._result_with_bad_issue(simple_result)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            store.save_run(result)

    def test_a_refused_save_persists_nothing(
        self, store: RunStore, simple_result: PipelineResult
    ) -> None:
        """Rollback, not a half-written run.

        The runs row is inserted before the issues; when the bad issue raises
        the transaction rolls back and even that row must be gone — a store
        holding a run with no issues, when the run had issues, is the silent
        corruption NEW-Y exists to end.
        """
        result = self._result_with_bad_issue(simple_result)
        with pytest.raises(sqlite3.IntegrityError):
            store.save_run(result)

        assert store.load_runs() == []
        assert store.load_issues("run-001") == []

    def test_a_negative_target_count_raises(
        self, store: RunStore, simple_result: PipelineResult
    ) -> None:
        """The strictness is not about dimensions specifically.

        Every CHECK in the schema now raises through ``save_run`` — a
        negative target count is the second shape, proving the fix is the
        statement family, not one column's constraint.
        """
        bad_summary = RuleRunResult(
            run_id="run-001",
            rule_name="impossible",
            targets_checked=-1,
            targets_failed=0,
            targets_error=0,
        )
        result = replace(simple_result, rules_run=[bad_summary])
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            store.save_run(result)


# ---------------------------------------------------------------------------
# load_runs
# ---------------------------------------------------------------------------


class TestLoadRuns:
    def _make_result(self, run_id: str, conn_id: str, status: str) -> PipelineResult:
        return PipelineResult(
            run_id=run_id,
            connection_id=conn_id,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            ended_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
            status=status,  # type: ignore[arg-type]
        )

    def test_filter_by_connection_id(self, store: RunStore) -> None:
        store.save_run(self._make_result("r1", "pg-prod", "success"))
        store.save_run(self._make_result("r2", "pg-dev", "success"))
        runs = store.load_runs(connection_id="pg-prod")
        assert len(runs) == 1
        assert runs[0]["run_id"] == "r1"

    def test_filter_by_status(self, store: RunStore) -> None:
        store.save_run(self._make_result("r1", "pg-prod", "success"))
        store.save_run(self._make_result("r2", "pg-prod", "failed"))
        failed = store.load_runs(status="failed")
        assert len(failed) == 1
        assert failed[0]["run_id"] == "r2"

    def test_limit(self, store: RunStore) -> None:
        for i in range(5):
            store.save_run(self._make_result(f"r{i}", "pg-prod", "success"))
        runs = store.load_runs(limit=3)
        assert len(runs) == 3

    def test_empty_store_returns_empty_list(self, store: RunStore) -> None:
        assert store.load_runs() == []


# ---------------------------------------------------------------------------
# load_metrics
# ---------------------------------------------------------------------------


class TestLoadMetrics:
    def test_filter_by_table(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        metrics = store.load_metrics("run-001", table_name="customers")
        assert all(m["table_name"] == "customers" for m in metrics)

    def test_filter_by_dimension(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        metrics = store.load_metrics("run-001", dimension="completeness")
        assert all(m["dimension"] == "completeness" for m in metrics)

    def test_metadata_is_deserialized(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        m = store.load_metrics("run-001")[0]
        assert isinstance(m["metadata"], dict)

    def test_unknown_run_id_returns_empty(self, store: RunStore) -> None:
        assert store.load_metrics("nonexistent") == []


# ---------------------------------------------------------------------------
# load_issues
# ---------------------------------------------------------------------------


class TestLoadIssues:
    def test_filter_by_severity(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        errors = store.load_issues("run-001", severity="error")
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"

    def test_filter_by_table(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        issues = store.load_issues("run-001", table_name="customers")
        assert len(issues) == 1

    def test_evidence_is_deserialized(self, store: RunStore, simple_result: PipelineResult) -> None:
        store.save_run(simple_result)
        i = store.load_issues("run-001")[0]
        assert isinstance(i["evidence"], dict)
        assert i["evidence"]["count"] == 42

    def test_unknown_run_id_returns_empty(self, store: RunStore) -> None:
        assert store.load_issues("nonexistent") == []
