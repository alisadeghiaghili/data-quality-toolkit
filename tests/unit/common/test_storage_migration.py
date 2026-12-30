"""Non-destructive RunStore migrations (parity DQT-13, part 1).

The store used to refuse its own past: ``init_schema`` stamped a version and
``_assert_store_is_current`` rejected anything that did not match exactly, in
either direction, telling the user to delete their history. A monitoring tool
whose value is the trend could not keep the trend.

This file holds the new contract:

* A store from version 3 through one below the current migrates **forward**
  through the ordered, purely additive chain, in one transaction, with every
  historical row intact -- runs, metrics, issues, rule results, and the
  cleansing plan/log that ``revert`` reads.
* A store **newer** than the running DQT is refused loudly (reading forwards
  would silently ignore columns), as is one **below the v3 baseline** or one
  that is not a readable database at all. Refusals name the file, the version
  found, and the fix -- and write nothing.
* ``alert_state`` (v6) exists after migration and round-trips the cooldown
  audit rows :mod:`dqt.alerts` suppression reads and writes.

The historical shapes are built honestly: the current schema is created, the
tables added *after* the target version are dropped, and the version stamp is
set -- every table that existed at the target version is byte-identical to
what that version wrote, because the history is purely additive (verified
against git: v3->v4 added ``run_excluded_tables``, v4->v5
``run_table_probes``, no column was ever altered).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dqt.common.storage import SCHEMA_VERSION, RunStore
from dqt.exceptions import StorageError

_NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)

#: Tables each version added *after* it, so building a store "at version N"
#: means dropping exactly these. The chain is purely additive (no column was
#: ever altered), so the remaining tables are the historical ones verbatim.
_ADDED_AFTER = {
    5: ("alert_state",),
    4: ("run_table_probes", "alert_state"),
    3: ("run_excluded_tables", "run_table_probes", "alert_state"),
}

_SEED_SQL = (
    "INSERT INTO runs (run_id, connection_id, started_at, ended_at, status,"
    " dqt_version) VALUES ('run-old', 'c1', '2026-01-01T00:00:00+00:00',"
    " '2026-01-01T00:05:00+00:00', 'success', '1.17.0')",
    "INSERT INTO run_metrics (run_id, schema_name, table_name, column_name,"
    " dimension, metric_name, score, value, metadata) VALUES"
    " ('run-old', 'main', 't', 'c', 'completeness', NULL, 0.75, 3.0, '{}')",
    "INSERT INTO run_issues (issue_id, run_id, schema_name, table_name,"
    " column_name, dimension, severity, message, evidence, rule_name) VALUES"
    " ('iss-old', 'run-old', 'main', 't', 'c', 'completeness', 'warning',"
    " 'An old problem.', '{}', 'r')",
    "INSERT INTO run_rule_results (run_id, rule_name, targets_checked,"
    " targets_failed, targets_error) VALUES ('run-old', 'r', 10, 1, 0)",
    "INSERT INTO cleansing_plans (plan_id, run_id, connection_id, configs,"
    " changes, fingerprint, created_at, applied_at) VALUES"
    " ('plan-old', 'run-old', 'c1', '[]', '[]', 'fp', '2026-01-01T00:00:00+00:00',"
    " NULL)",
    "INSERT INTO cleansing_log (plan_id, operation, schema_name, table_name,"
    " column_name, row_key, before_value, after_value, logged_at) VALUES"
    " ('plan-old', 'standardize', 'main', 't', 'c', '1', '\"x\"', '\"X\"',"
    " '2026-01-01T00:01:00+00:00')",
)


def _build_store_at(path: Path, version: int) -> None:
    """Create a store file shaped like *version*, seeded with history rows.

    Args:
        path: Where the store file lives.
        version: The historical version to shape (3, 4 or 5).

    Example:
        _build_store_at(tmp_path / "runs.db", 4)
    """
    RunStore(db_path=path).init_schema()
    with sqlite3.connect(path) as conn:
        for table in _ADDED_AFTER[version]:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for statement in _SEED_SQL:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")


def _user_version(path: Path) -> int:
    """Return the file's ``PRAGMA user_version``.

    Args:
        path: The store file.

    Returns:
        The version stamp as written.

    Example:
        assert _user_version(tmp_path / "runs.db") == SCHEMA_VERSION
    """
    with sqlite3.connect(path) as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


class TestForwardMigrations:
    def test_a_v4_store_migrates_with_every_row_intact(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        _build_store_at(db, 4)

        RunStore(db_path=db).init_schema()

        assert _user_version(db) == SCHEMA_VERSION
        store = RunStore(db_path=db)
        runs = store.load_runs()
        assert [r["run_id"] for r in runs] == ["run-old"]
        assert runs[0]["dqt_version"] == "1.17.0"
        metrics = store.load_metrics("run-old")
        assert len(metrics) == 1
        assert metrics[0]["score"] == 0.75
        issues = store.load_issues("run-old")
        assert [i["issue_id"] for i in issues] == ["iss-old"]
        summaries = store.load_rule_results("run-old")
        assert summaries[0]["rule_name"] == "r"
        # The cleansing history revert() reads survives byte-for-byte.
        plan = store.load_cleansing_plan("plan-old")
        assert plan is not None
        assert plan.plan_id == "plan-old"
        assert plan.fingerprint == "fp"
        log = store.load_cleansing_log("plan-old")
        assert len(log) == 1
        # before_value is stored as JSON (the v3 shape) and read back parsed.
        assert log[0]["before_value"] == "x"

    def test_a_v3_store_migrates_and_gains_the_later_tables(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        _build_store_at(db, 3)

        RunStore(db_path=db).init_schema()

        assert _user_version(db) == SCHEMA_VERSION
        store = RunStore(db_path=db)
        assert [r["run_id"] for r in store.load_runs()] == ["run-old"]
        assert store.load_rule_results("run-old")[0]["targets_failed"] == 1
        # The tables v4, v5 and v6 added now exist.
        with sqlite3.connect(db) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        assert {"run_excluded_tables", "run_table_probes", "alert_state"} <= tables

    def test_a_v5_store_migrates_and_gains_alert_state(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        _build_store_at(db, 5)

        RunStore(db_path=db).init_schema()

        assert _user_version(db) == SCHEMA_VERSION
        with sqlite3.connect(db) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        assert "alert_state" in tables
        assert [r["run_id"] for r in RunStore(db_path=db).load_runs()] == ["run-old"]


class TestRefusalsWriteNothing:
    def test_a_future_store_is_refused_and_untouched(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        _build_store_at(db, 5)
        with sqlite3.connect(db) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 99}")

        with pytest.raises(StorageError, match=db.name) as raised:
            RunStore(db_path=db).init_schema()

        assert "newer DQT" in str(raised.value)
        # The refusal wrote nothing: the version and the rows are untouched.
        assert _user_version(db) == SCHEMA_VERSION + 99
        assert len(RunStore(db_path=db).load_metrics("run-old")) == 1

    def test_a_pre_baseline_store_is_refused(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        _build_store_at(db, 4)
        with sqlite3.connect(db) as conn:
            conn.execute("PRAGMA user_version = 2")

        with pytest.raises(StorageError, match=db.name):
            RunStore(db_path=db).init_schema()

        assert _user_version(db) == 2

    def test_a_versionless_store_with_tables_is_corruption(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        _build_store_at(db, 5)
        with sqlite3.connect(db) as conn:
            conn.execute("PRAGMA user_version = 0")

        with pytest.raises(StorageError, match=db.name):
            RunStore(db_path=db).init_schema()

    def test_a_file_that_is_not_a_database_is_refused(self, tmp_path: Path) -> None:
        db = tmp_path / "runs.db"
        db.write_bytes(b"this is not a SQLite file at all, just bytes")

        with pytest.raises(StorageError, match="not a readable SQLite database"):
            RunStore(db_path=db).init_schema()

        # The garbage is still garbage -- a refused store is never overwritten.
        assert db.read_bytes().startswith(b"this is not")


class TestFreshAndAlertState:
    def test_a_fresh_store_is_current(self, tmp_path: Path) -> None:
        db = tmp_path / "nested" / "runs.db"
        RunStore(db_path=db).init_schema()

        assert _user_version(db) == SCHEMA_VERSION
        with sqlite3.connect(db) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        assert "alert_state" in tables

    def test_reinit_at_the_current_version_is_safe(self, tmp_path: Path) -> None:
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()
        store.init_schema()
        assert store.load_runs() == []

    def test_alert_state_round_trips(self, tmp_path: Path) -> None:
        store = RunStore(db_path=tmp_path / "runs.db")
        store.init_schema()

        assert store.load_alert_last_sent("slack|c1") is None

        store.record_alert_sent("slack|c1", "run-1", _NOW)
        assert store.load_alert_last_sent("slack|c1") == _NOW

        # A second delivery overwrites: the cooldown reads the newest.
        later = datetime(2026, 12, 30, 13, 0, 0, tzinfo=UTC)
        store.record_alert_sent("slack|c1", "run-2", later)
        assert store.load_alert_last_sent("slack|c1") == later
        assert store.load_alert_last_sent("slack|c2") is None
