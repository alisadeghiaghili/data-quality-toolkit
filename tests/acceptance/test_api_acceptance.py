"""The complete-feature acceptance suite — the API facet.

The same hand-derived world as the CLI facet, exercised through the Python
API: RunStore strictness (NEW-Y's contract, end to end), the semantic
validator's three finding classes, a cleansing plan/apply/revert
round-trip (deduplicate + quarantine, on a copy — never the demo
database), and live two-run drift detection with a mutation between the
runs. Ported from the 2026-12-15 scratch verification (11/11 checks).
"""

from __future__ import annotations

import pathlib
import sqlite3
from datetime import UTC, datetime

import pytest

from dqt.common.models import (
    CleansingConfig,
    ConnectionConfig,
    DQIssue,
    DQMetric,
    DQPipelineConfig,
    MonitoringConfig,
    PipelineResult,
)
from dqt.common.storage import RunStore
from dqt.sql.cleansing import cleanse_apply, cleanse_plan, quarantine_ddl, revert
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.schema_discovery import discover_schema


def _mk_result(issue_dims: list[str], run_id: str = "run-api") -> PipelineResult:
    """A PipelineResult whose issues carry the given dimensions."""
    issues = [
        DQIssue(
            issue_id=f"iss-{i}",
            run_id=run_id,
            dimension=dim,  # type: ignore[arg-type]
            severity="error",
            message=f"probe issue {i}",
            evidence={},
        )
        for i, dim in enumerate(issue_dims)
    ]
    metric = DQMetric(run_id=run_id, score=0.9, dimension="completeness")  # type: ignore[arg-type]
    now = datetime.now(UTC)
    return PipelineResult(
        run_id=run_id,
        connection_id="api",
        started_at=now,
        ended_at=now,
        status="success",
        metrics=[metric],
        issues=issues,
    )


def _store_counts(path: pathlib.Path) -> tuple[int, int, int]:
    connection = sqlite3.connect(path)
    try:
        runs = connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        issues = connection.execute("SELECT COUNT(*) FROM run_issues").fetchone()[0]
        metrics = connection.execute("SELECT COUNT(*) FROM run_metrics").fetchone()[0]
        return int(runs), int(issues), int(metrics)
    finally:
        connection.close()


class TestRunStoreStrictness:
    """NEW-Y's contract end to end: idempotent re-save, loud refusal,
    total rollback."""

    def test_a_valid_run_persists(self, tmp_path: pathlib.Path) -> None:
        store_path = tmp_path / "store.db"
        store = RunStore(store_path)
        store.init_schema()
        store.save_run(_mk_result(["completeness", "validity"]))
        assert _store_counts(store_path) == (1, 2, 1)

    def test_a_re_save_is_idempotent(self, tmp_path: pathlib.Path) -> None:
        store_path = tmp_path / "store.db"
        store = RunStore(store_path)
        store.init_schema()
        result = _mk_result(["completeness", "validity"])
        store.save_run(result)
        store.save_run(result)
        assert _store_counts(store_path) == (1, 2, 1)

    def test_an_out_of_set_dimension_raises_and_rolls_back(self, tmp_path: pathlib.Path) -> None:
        store_path = tmp_path / "store.db"
        store = RunStore(store_path)
        store.init_schema()
        store.save_run(_mk_result(["completeness", "validity"]))
        before = _store_counts(store_path)
        result = _mk_result(["completeness", "accuracy"])
        with pytest.raises(sqlite3.IntegrityError):
            store.save_run(result)
        assert _store_counts(store_path) == before, "a refused save persists nothing"
        connection = sqlite3.connect(store_path)
        try:
            accuracy = connection.execute(
                "SELECT COUNT(*) FROM run_issues WHERE dimension = 'accuracy'"
            ).fetchone()[0]
        finally:
            connection.close()
        assert int(accuracy) == 0


class TestSemanticValidator:
    """The three finding classes, on the hand-built bad-semantics file."""

    def test_all_three_classes_are_flagged(self, assets_dir: pathlib.Path) -> None:
        from dqt.common.config_loader import load_rules
        from dqt.semantic import validate_rules

        rules = load_rules(str(assets_dir / "bad-semantics.yaml"))
        findings = validate_rules(rules)
        kinds = [str(getattr(finding, "kind", finding)) for finding in findings]
        # Hand-counted in demo_assets: 1 duplicate name + 3 duplicate rules
        # + 3 conflicting ranges = 7 findings.
        assert kinds.count("duplicate_rule_name") == 1
        assert kinds.count("duplicate_rule") == 3
        assert kinds.count("conflicting_range") == 3


class TestCleansingRoundTrip:
    """Plan → apply → revert on a COPY: deduplicate + quarantine, with the
    row counts hand-derived (8 rows -> apply removes the duplicate 'ali' and
    quarantines the NULL-email row -> 6 left, 1 quarantined -> revert
    restores 8, quarantine empty)."""

    def test_apply_moves_rows_and_revert_restores_them(self, demo_db_copy: pathlib.Path) -> None:
        config = ConnectionConfig(id="cleanse", dsn=f"sqlite:///{demo_db_copy}", read_only=False)
        customers = next(t for t in discover_schema(config) if t.table_name == "customers")
        connection = sqlite3.connect(demo_db_copy)
        try:
            connection.executescript(
                quarantine_ddl(SqliteDialect(), customers, "customers_quarantined")
            )
            connection.commit()
        finally:
            connection.close()

        store = RunStore(demo_db_copy.parent / "cleanse_store.db")
        store.init_schema()
        plan = cleanse_plan(
            config,
            [
                CleansingConfig(
                    table_name="customers",
                    column_name=None,
                    operation="deduplicate",
                    params={"key_columns": ["name"], "keep": "first"},
                ),
                CleansingConfig(
                    table_name="customers",
                    column_name=None,
                    operation="quarantine",
                    params={
                        "rule": {"expression": "NOT NULL", "column": "email"},
                        "reason": "acceptance-suite round trip",
                    },
                ),
            ],
            store=store,
        )
        cleanse_apply(plan.plan_id, config, store=store)

        def counts() -> tuple[int, int]:
            connection = sqlite3.connect(demo_db_copy)
            try:
                live = connection.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
                quarantined = connection.execute(
                    "SELECT COUNT(*) FROM customers_quarantined"
                ).fetchone()[0]
                return int(live), int(quarantined)
            finally:
                connection.close()

        assert counts() == (6, 1), "apply: one dedupe + one quarantine"
        revert(plan.plan_id, config, store=store)
        assert counts() == (8, 0), "revert: everything back"


class TestDriftDetection:
    """Two real pipeline runs with a mutation between: run 2 must report the
    score drop (4 NULL-email rows: completeness null ratio 1/8 -> 5/12, a
    ~0.29 drop against a 0.05 bound)."""

    def test_the_second_run_reports_the_drop(self, demo_db_copy: pathlib.Path) -> None:
        store_path = demo_db_copy.parent / "drift_store.db"
        store = RunStore(store_path)
        store.init_schema()
        pipeline = DQTPipeline(
            ConnectionConfig(id="drift", dsn=f"sqlite:///{demo_db_copy}"),
            DQPipelineConfig(
                connection_id="drift",
                rule_files=[],
                monitoring=MonitoringConfig(max_score_drop=0.05),
            ),
            store_path=store_path,
            report_dir=demo_db_copy.parent,
        )
        first, _ = pipeline.run()
        assert first.status == "success"

        connection = sqlite3.connect(demo_db_copy)
        try:
            connection.executemany(
                "INSERT INTO customers (id, name, email, status, balance, shipped_at) "
                "VALUES (?, ?, NULL, 'active', 10.0, NULL)",
                [(i, f"drift{i}") for i in range(9, 13)],
            )
            connection.commit()
        finally:
            connection.close()

        second, _ = pipeline.run()
        drift_issues = [i for i in second.issues if "previous_score" in i.evidence]
        assert drift_issues, "run 2 must report the score drop as drift"
