"""
dqt.common.storage
==================

Lightweight storage backend for DQT pipeline runs, data-quality metrics,
and data-quality issues.

This module stores only DQT run metadata plus data-quality metrics/issues
used by monitoring, UI exploration, and report generation. It is strictly
about data quality; it does not store service/performance monitoring data
such as latency, CPU, wait stats, or uptime.

Security notes:
    - This store never persists database credentials or DSNs.
    - Only ``connection_id`` (an opaque identifier) and data-quality results
      are stored.  The actual DSN lives solely in ``ConnectionConfig`` at
      runtime and is never written here.
    - All write operations are safe for concurrent readers; destructive
      operations (DROP, DELETE without filter) are intentionally absent.

Default backend: SQLite (via the standard-library ``sqlite3`` module).
The core tables are::

    runs(run_id, connection_id, started_at, ended_at, status)
    run_metrics(run_id, schema_name, table_name, column_name,
                dimension, score, value, metadata)
    run_issues(issue_id, run_id, schema_name, table_name, column_name,
               dimension, severity, message, evidence, rule_name)

-- with rule summaries, cleansing plans/logs, excluded tables, change-gate
probes and the alert-suppression state beside them. The complete, current set
is exactly what :meth:`RunStore._current_ddl` creates, and
:data:`SCHEMA_VERSION` (with :data:`_MIGRATION_DDL`) is what carries an
existing store up to it: forward migrations from version 3 preserve every
row, while a newer or unrecognisable store is refused by name.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from dqt.common.models import (
    CleansingConfig,
    CleansingLog,
    CleansingPlan,
    DQIssue,
    DQMetric,
    PipelineResult,
)
from dqt.exceptions import StorageError

# ---------------------------------------------------------------------------
# Default database path (can be overridden via RunStore constructor)
# ---------------------------------------------------------------------------

_DEFAULT_DB_PATH: Path = Path("dqt_runs.db")


#: Schema version written to ``PRAGMA user_version``.
#:
#: One integer, rather than a growing chain of "does this column exist yet"
#: probes: each of those only ever detects the specific past it was taught
#: about. Bump it whenever the DDL below changes, or whenever what is written
#: into a column changes shape, AND add the step that carries an existing
#: store across: since parity DQT-13 (2026-12-30) the store migrates forward
#: through the ordered chain in :data:`_MIGRATION_DDL` instead of refusing
#: its own past. A store below :data:`_MIGRATION_BASELINE`, or above this
#: version, is still refused -- loudly, by name, with no rows touched.
#:
#: 3 (`NEW-U`): cleansing_log's before_value and after_value are JSON. They
#: were written raw, which worked for the strings standardize produces and
#: could not store the whole-row dict deduplicate produces at all.
#:
#: 4: added ``run_excluded_tables``, so a run persists which tables the
#: include/exclude filters dropped and why -- the UI shows a run's exclusions
#: instead of them vanishing into the result.
#:
#: 5: added ``run_table_probes``, so the change gate can compare a probe
#: column against the previous run's recorded value instead of re-deriving
#: what "nothing changed" means.
#:
#: 6: added ``alert_state``, so alert suppression survives the process: a
#: scheduled job is a fresh process each run, and honest cooldowns need the
#: last delivery to be durable (parity DQT-13).
SCHEMA_VERSION = 6

#: The oldest store version this DQT migrates forward from. A store below it
#: is refused, not guessed at: a pre-baseline schema is not reconstructible
#: from what this code knows, and half-migrating one is worse than refusing.
_MIGRATION_BASELINE = 3

#: Ordered forward migrations, keyed by the version they migrate FROM: the
#: DDL that carries a store of that version to the next. Every step is
#: purely additive -- new tables and indexes, ``CREATE ... IF NOT EXISTS``,
#: which never touches an existing row -- so the whole chain runs in one
#: transaction and history survives intact. The shapes mirror
#: :meth:`RunStore._current_ddl`; they are frozen history (what each version
#: bump actually ran), kept verbatim rather than regenerated from the live
#: DDL, so a migration cannot drift with later comment edits.
_MIGRATION_DDL: dict[int, tuple[str, ...]] = {
    3: (
        """
        CREATE TABLE IF NOT EXISTS run_excluded_tables (
            run_id      TEXT NOT NULL REFERENCES runs(run_id),
            schema_name TEXT NOT NULL,
            table_name  TEXT NOT NULL,
            reason      TEXT NOT NULL,
            PRIMARY KEY (run_id, schema_name, table_name)
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_run_excluded_tables_run_id
            ON run_excluded_tables(run_id);
        """,
    ),
    4: (
        """
        CREATE TABLE IF NOT EXISTS run_table_probes (
            run_id      TEXT NOT NULL REFERENCES runs(run_id),
            schema_name TEXT NOT NULL DEFAULT '',
            table_name  TEXT NOT NULL,
            probe_value TEXT NOT NULL,
            PRIMARY KEY (run_id, schema_name, table_name)
        );
        """,
    ),
    5: (
        """
        CREATE TABLE IF NOT EXISTS alert_state (
            alert_key    TEXT PRIMARY KEY,
            last_sent_at TEXT NOT NULL,
            last_run_id  TEXT NOT NULL DEFAULT ''
        );
        """,
    ),
}

#: Every table this DQT manages. Used to tell a fresh store file (no tables,
#: no version) from a pre-versioning artifact (tables, no version): the
#: first is created, the second is refused.
_DQT_TABLES = (
    "runs",
    "run_metrics",
    "run_issues",
    "run_rule_results",
    "cleansing_plans",
    "cleansing_log",
    "run_excluded_tables",
    "run_table_probes",
    "alert_state",
)

#: How long a queued writer waits for the write lock, in seconds. SQLite's
#: default five is shorter than a realistic busy moment -- a fleet run has
#: several pipelines saving at once, and one open report or DDL transaction
#: can hold the lock past five. Thirty keeps a queued writer waiting instead
#: of raising "database is locked" at the worst possible moment.
_BUSY_TIMEOUT_SECONDS = 30.0


class RunStore:
    """SQLite-backed store for DQT pipeline run results.

    ``RunStore`` manages three tables that record the outcome of every DQT
    pipeline run:

    * **runs** – one row per pipeline run (metadata only; no credentials).
    * **run_metrics** – one row per :class:`~dqt.common.models.DQMetric`
      produced during a run.
    * **run_issues** – one row per :class:`~dqt.common.models.DQIssue`
      detected during a run.

    The store is intentionally lightweight: it uses the standard-library
    ``sqlite3`` module with no external ORM dependencies.  It is suitable for
    local development, CI, and single-server deployments.  For larger
    deployments substitute a proper database backend behind the same interface.

    Security contract:
        This class NEVER stores DSNs, passwords, or any connection credentials.
        Only ``connection_id`` (an opaque string) is written to ``runs``.

    Args:
        db_path: Path to the SQLite database file.  Created automatically if
            it does not exist.  Defaults to ``dqt_runs.db`` in the current
            working directory.

    Example::

        store = RunStore("~/.dqt/history.db")
        store.init_schema()
        store.save_run(pipeline_result)
        runs = store.load_runs()
    """

    def __init__(self, db_path: str | Path = _DEFAULT_DB_PATH) -> None:
        """Point the store at a SQLite file, without opening it.

        The path is resolved eagerly so that a later relative call, or a
        process that changed directory in between, still reaches the same
        file. Nothing is created here: :meth:`init_schema` does that, and it
        is where the schema-version guard runs.

        Args:
            db_path: Where the store lives. Created on first
                :meth:`init_schema`.

        Example:
            store = RunStore(db_path="dqt_runs.db")
        """
        self._db_path: Path = Path(db_path).expanduser().resolve()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        """Open and return a new SQLite connection with sensible defaults.

        Prefer :meth:`_transaction`, which closes what it opens. This is the
        raw open, kept separate so the closing policy lives in exactly one
        place.

        The ``timeout`` is the busy handler: concurrent writers queue behind
        the write lock instead of failing on it (see
        :data:`_BUSY_TIMEOUT_SECONDS`), and WAL -- set below -- lets readers
        proceed while a writer holds the lock.

        Returns:
            A connection with row access by name and foreign keys enforced.

        Example:
            connection = store._connect()
        """
        conn = sqlite3.connect(str(self._db_path), timeout=_BUSY_TIMEOUT_SECONDS)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Open a connection, run a transaction in it, and close it (`NEW-T`).

        Every method used ``with self._transaction() as conn:``. In ``sqlite3``
        that context manager is a **transaction**, not a close -- it commits
        or rolls back and leaves the connection open -- so each call leaked
        one until garbage collection.

        **The order is the whole point.** The inner ``with conn`` ends first,
        committing on success or rolling back on an exception, and only then
        does ``finally`` close. Reversing those would close before the commit
        and lose the write silently.

        Yields:
            The open connection, inside a transaction.

        Example:
            with store._transaction() as conn:
                conn.execute("SELECT 1")
        """
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Schema management
    # ------------------------------------------------------------------

    def _read_schema_version(self) -> int | None:
        """Return the store's ``PRAGMA user_version``, or None when no file.

        A file that exists but is not a readable SQLite database is
        corruption, not a fresh store: it is refused as
        :class:`~dqt.exceptions.StorageError` rather than treated as empty,
        because overwriting it would destroy whatever was in it.

        Returns:
            The version integer the file claims, or ``None`` when the path
            does not exist yet.

        Raises:
            StorageError: If the file is not a readable database.

        Example:
            version = store._read_schema_version()
        """
        if not self._db_path.exists():
            return None
        try:
            with self._transaction() as conn:
                return int(conn.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.DatabaseError as error:
            raise StorageError(
                f"The run store at {self._db_path} is not a readable SQLite database: "
                f"{error}. Delete it and re-run, or point --store at a new path."
            ) from error

    def _has_dqt_tables(self) -> bool:
        """Report whether any DQT-managed table exists in the store file.

        The fresh-store test needs it: a file with no version and no tables
        is a store not yet written (fresh), while the same absence of a
        version *with* tables is a pre-versioning artifact -- corruption,
        refused by :meth:`init_schema`.

        Returns:
            True when at least one table DQT manages is present.

        Example:
            if store._has_dqt_tables(): ...
        """
        with self._transaction() as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        present = {row[0] for row in rows}
        return any(name in present for name in _DQT_TABLES)

    def init_schema(self) -> None:
        """Bring the store file up to the current schema, preserving history.

        Three cases, decided by ``PRAGMA user_version``:

        * **Fresh** (no file, or no version and no DQT tables): create the
          current schema from scratch.
        * **Behind but migratable** (version 3 to one below the current):
          run the ordered, purely additive migrations in
          :data:`_MIGRATION_DDL`, then the current schema's full DDL as a
          completeness pass, in one transaction -- either the store reaches
          the current schema with every row intact, or it stays exactly as
          it was. Parity DQT-13 replaced the old refuse-and-recreate.
        * **Ahead, below the baseline, or unreadable**: refused loudly as
          :class:`~dqt.exceptions.StorageError`, naming the file, the version
          found and the fix. Nothing is written on refusal.

        Safe to call multiple times at the current version (every statement
        is ``CREATE ... IF NOT EXISTS``). The database file and any missing
        parent directories are created automatically.

        Raises:
            StorageError: If the file is newer than this DQT writes, predates
                the migration baseline, or is not a readable database. The
                refusal writes nothing.

        Example::

            store = RunStore()
            store.init_schema()  # idempotent; migrates a v3-v5 store forward
        """
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        version = self._read_schema_version()
        if version is None or (version == 0 and not self._has_dqt_tables()):
            # A fresh file -- or one SQLite created but never written to.
            self._write_current_schema()
            return
        if version > SCHEMA_VERSION:
            raise StorageError(
                f"The run store at {self._db_path} was written by a newer DQT: "
                f"its schema version is {version}, and this DQT writes "
                f"{SCHEMA_VERSION}. Reading it forwards would silently ignore "
                "columns this DQT does not know -- the half-understood schema "
                "the version stamp exists to prevent. Upgrade DQT, or point "
                "--store at a new path."
            )
        if version < _MIGRATION_BASELINE:
            raise StorageError(
                f"The run store at {self._db_path} carries schema version "
                f"{version}, which predates this DQT's migration baseline "
                f"({_MIGRATION_BASELINE}) or is a version DQT does not "
                "recognise. Its schema is not reconstructible from what this "
                "DQT knows, so nothing was touched. Delete it and re-run, or "
                "point --store at a new path."
            )
        if version == SCHEMA_VERSION:
            # Already current: the idempotent re-init path.
            self._write_current_schema()
            return
        # Behind but migratable: ordered forward steps, each purely additive,
        # plus the completeness pass, in one transaction.
        with self._transaction() as conn:
            for source in range(version, SCHEMA_VERSION):
                for statement in _MIGRATION_DDL[source]:
                    conn.execute(statement)
            for statement in self._current_ddl():
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _current_ddl(self) -> list[str]:
        """Return every DDL statement of the current schema, in order.

        The single source of the live schema: a fresh store and the tail of
        every migration run exactly these statements, so the two can never
        drift into different shapes.

        Returns:
            The DDL statements, each one statement, ``CREATE ... IF NOT
            EXISTS`` throughout.

        Example:
            statements = store._current_ddl()
        """
        ddl = [
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id        TEXT PRIMARY KEY,
                connection_id TEXT NOT NULL,
                started_at    TEXT NOT NULL,
                ended_at      TEXT NOT NULL,
                status        TEXT NOT NULL
                              CHECK (status IN ('success', 'failed', 'partial')),
                -- Which DQT produced this run. Scores are only comparable
                -- within a version line, so a trend spanning two versions has
                -- to be able to say so. Empty means the result did not state
                -- one; it is never guessed from what happens to be installed.
                dqt_version   TEXT NOT NULL DEFAULT ''
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS run_metrics (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      TEXT    NOT NULL REFERENCES runs(run_id),
                schema_name TEXT,
                table_name  TEXT,
                column_name TEXT,
                -- Nullable: a raw measurement such as row_count is not a
                -- quality dimension, and forcing it into this column is the
                -- defect NEW-A removes. The CHECK keeps section 0.1's closed
                -- set true in the database, not only in Python.
                dimension   TEXT
                            CHECK (dimension IS NULL OR dimension IN (
                                'completeness', 'validity', 'uniqueness',
                                'consistency', 'referential_integrity', 'timeliness'
                            )),
                metric_name TEXT,
                score       REAL    NOT NULL,
                value       REAL,
                metadata    TEXT    DEFAULT '{}',
                -- Table-level: exactly one of the two, mirroring
                -- DQMetric.__post_init__ so direct SQL cannot store a row the
                -- model would refuse to construct.
                CHECK ((dimension IS NULL) <> (metric_name IS NULL))
            );
            """,
            # Following one metric across runs filters on the scope and
            # leaves run_id free, so the natural-key index -- which leads
            # with run_id -- cannot serve it. Adding an index changes no
            # stored data, so this needs no schema-version bump and no
            # existing store is refused.
            """
            CREATE INDEX IF NOT EXISTS idx_run_metrics_identity
                ON run_metrics(
                    COALESCE(schema_name, ''),
                    COALESCE(table_name, ''),
                    COALESCE(column_name, ''),
                    COALESCE(dimension, ''),
                    COALESCE(metric_name, '')
                );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_run_metrics_run_id
                ON run_metrics(run_id);
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_run_metrics_natural_key
                ON run_metrics(
                    run_id,
                    COALESCE(schema_name, ''),
                    COALESCE(table_name, ''),
                    COALESCE(column_name, ''),
                    -- Both, coalesced: SQLite treats NULLs as distinct, so
                    -- indexing the nullable dimension alone would let two
                    -- identical row_count metrics both be stored.
                    COALESCE(dimension, ''),
                    COALESCE(metric_name, '')
                );
            """,
            """
            CREATE TABLE IF NOT EXISTS run_issues (
                issue_id    TEXT PRIMARY KEY,
                run_id      TEXT NOT NULL REFERENCES runs(run_id),
                schema_name TEXT,
                table_name  TEXT,
                column_name TEXT,
                -- An issue is always a judgement, so unlike a metric this
                -- stays NOT NULL: there is no measurement case here.
                dimension   TEXT NOT NULL
                            CHECK (dimension IN (
                                'completeness', 'validity', 'uniqueness',
                                'consistency', 'referential_integrity', 'timeliness'
                            )),
                severity    TEXT NOT NULL
                            CHECK (severity IN ('info', 'warning', 'error', 'critical')),
                message     TEXT NOT NULL,
                evidence    TEXT DEFAULT '{}',
                rule_name   TEXT
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_run_issues_run_id
                ON run_issues(run_id);
            """,
            """
            CREATE TABLE IF NOT EXISTS run_rule_results (
                run_id          TEXT    NOT NULL REFERENCES runs(run_id),
                rule_name       TEXT    NOT NULL,
                -- Zero is the value this table exists for: a rule whose scope
                -- matches nothing reports no failures, which reads exactly
                -- like a rule that passes.
                targets_checked INTEGER NOT NULL CHECK (targets_checked >= 0),
                targets_failed  INTEGER NOT NULL CHECK (targets_failed >= 0),
                targets_error   INTEGER NOT NULL CHECK (targets_error >= 0),
                PRIMARY KEY (run_id, rule_name)
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_run_rule_results_rule_name
                ON run_rule_results(rule_name);
            """,
            """
            CREATE TABLE IF NOT EXISTS cleansing_plans (
                plan_id       TEXT PRIMARY KEY,
                -- Nullable and ON DELETE SET NULL: a plan's audit value has
                -- to outlive the run's retention window. A plan is typically
                -- produced during a run but applied and reverted independently
                -- of it, which is why it has its own identity (DQT-05, Q2).
                run_id        TEXT REFERENCES runs(run_id) ON DELETE SET NULL,
                connection_id TEXT NOT NULL,
                configs       TEXT NOT NULL,
                changes       TEXT NOT NULL,
                fingerprint   TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                applied_at    TEXT
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS cleansing_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id      TEXT NOT NULL REFERENCES cleansing_plans(plan_id),
                operation    TEXT NOT NULL,
                schema_name  TEXT,
                table_name   TEXT NOT NULL,
                column_name  TEXT,
                row_key      TEXT NOT NULL,
                before_value TEXT,
                after_value  TEXT,
                logged_at    TEXT NOT NULL
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_cleansing_log_plan_id
                ON cleansing_log(plan_id);
            """,
            """
            CREATE TABLE IF NOT EXISTS run_excluded_tables (
                run_id      TEXT NOT NULL REFERENCES runs(run_id),
                schema_name TEXT NOT NULL,
                table_name  TEXT NOT NULL,
                reason      TEXT NOT NULL,
                PRIMARY KEY (run_id, schema_name, table_name)
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_run_excluded_tables_run_id
                ON run_excluded_tables(run_id);
            """,
            """
            CREATE TABLE IF NOT EXISTS run_table_probes (
                run_id      TEXT NOT NULL REFERENCES runs(run_id),
                schema_name TEXT NOT NULL DEFAULT '',
                table_name  TEXT NOT NULL,
                probe_value TEXT NOT NULL,
                PRIMARY KEY (run_id, schema_name, table_name)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS alert_state (
                alert_key    TEXT PRIMARY KEY,
                last_sent_at TEXT NOT NULL,
                last_run_id  TEXT NOT NULL DEFAULT ''
            );
            """,
        ]
        return ddl

    def _write_current_schema(self) -> None:
        """Create every current-schema object, then stamp the version.

        Safe to call repeatedly (every statement is ``CREATE ... IF NOT
        EXISTS``). The stamp goes last, so a file only claims this version
        once every statement above has actually run: a crash midway leaves a
        store the migration will redo or the guard will refuse, rather than
        one it will half-trust.

        Example:
            store._write_current_schema()
        """
        with self._transaction() as conn:
            for stmt in self._current_ddl():
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def save_run(self, result: PipelineResult) -> None:
        """Persist a complete pipeline run result to the store.

        Writes one row to ``runs``, N rows to ``run_metrics`` (one per
        :class:`~dqt.common.models.DQMetric` in *result*), and M rows to
        ``run_issues`` (one per :class:`~dqt.common.models.DQIssue`), one row
        per summary to ``run_rule_results``, and one row per excluded table to
        ``run_excluded_tables``.

        Re-saving a run whose ``run_id`` is already stored is idempotent: each
        insert names its own key (``ON CONFLICT ... DO NOTHING``), so a
        duplicate row is skipped while every *constraint* violation still
        raises. This used to be ``INSERT OR IGNORE``, which ignored constraint
        violations too — a ``DQIssue`` whose dimension was outside the closed
        set was dropped without a word and the run saved without it (BACKLOG
        NEW-Y). The semantics are measured, not remembered: SQLite resolves
        key conflicts under ``DO NOTHING`` but raises ``IntegrityError`` for
        CHECK and NOT NULL violations. A failing save rolls back its
        transaction — a refused save persists nothing, not a partial run.

        ``run_metrics``' idempotency key is the expression-based UNIQUE index
        (the COALESCEd natural key), which a conflict target cannot express,
        so that one insert carries no target.

        Args:
            result: A fully populated :class:`~dqt.common.models.PipelineResult`
                produced by ``DQTPipeline.run()``.

        Raises:
            sqlite3.IntegrityError: If any row violates a table constraint —
                for example a dimension outside the closed set, or a negative
                target count. The transaction rolls back; nothing from this
                save is persisted.

        Example::

            store.save_run(pipeline_result)
        """
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO runs
                    (run_id, connection_id, started_at, ended_at, status, dqt_version)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO NOTHING
                """,
                (
                    result.run_id,
                    result.connection_id,
                    result.started_at.isoformat(),
                    result.ended_at.isoformat(),
                    result.status,
                    result.dqt_version,
                ),
            )
            conn.executemany(
                """
                INSERT INTO run_metrics
                    (run_id, schema_name, table_name, column_name,
                     dimension, metric_name, score, value, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                [self._metric_row(result.run_id, m) for m in result.metrics],
            )
            conn.executemany(
                """
                INSERT INTO run_issues
                    (issue_id, run_id, schema_name, table_name, column_name,
                     dimension, severity, message, evidence, rule_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue_id) DO NOTHING
                """,
                [self._issue_row(i) for i in result.issues],
            )
            conn.executemany(
                """
                INSERT INTO run_rule_results
                    (run_id, rule_name, targets_checked, targets_failed, targets_error)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id, rule_name) DO NOTHING
                """,
                [
                    (
                        result.run_id,
                        summary.rule_name,
                        summary.targets_checked,
                        summary.targets_failed,
                        summary.targets_error,
                    )
                    for summary in result.rules_run
                ],
            )
            conn.executemany(
                """
                INSERT INTO run_excluded_tables
                    (run_id, schema_name, table_name, reason)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id, schema_name, table_name) DO NOTHING
                """,
                [
                    (result.run_id, e.schema_name, e.table_name, e.reason)
                    for e in result.excluded_tables
                ],
            )

    def count_issues_by_severity(self, run_id: str) -> dict[str, int]:
        """Count a run's issues by severity, grouped in the database.

        Args:
            run_id: The run to count.

        Returns:
            Severity to count. A severity with no issues is absent rather
            than zero -- whether to show a zero is the caller's decision, and
            this layer does not own the vocabulary.

        Example:
            counts = store.count_issues_by_severity("run-001")
        """
        return self._count_issues_by("severity", run_id)

    def count_issues_by_dimension(self, run_id: str) -> dict[str, int]:
        """Count a run's issues by dimension, grouped in the database.

        Args:
            run_id: The run to count.

        Returns:
            Dimension to count, absent where there are none.

        Example:
            counts = store.count_issues_by_dimension("run-001")
        """
        return self._count_issues_by("dimension", run_id)

    def average_score_by_dimension(self, run_id: str) -> dict[str, float]:
        """Average a run's metric scores per dimension.

        Args:
            run_id: The run to read.

        Reads the run-level rollup the pipeline stores (`F7`) rather than
        averaging here. Averaging in this method was the original design and
        became wrong the moment rollups existed: the rollup rows are
        themselves dimension rows, so a mean over everything counts each
        column once and then counts it again through its table's summary.

        **The fallback is not only for old stores.** Two cases reach it, and
        the second is permanent:

        * Runs stored before `F7` carry no rollup at all. Dropping the
          fallback would blank the dimension scores on every historical run
          in an existing store -- deleting history, just less obviously.
        * A dimension scored only at **table** scope has no column scores to
          roll up, so it never gets a run-level row.
          ``referential_integrity`` is that dimension in every current run:
          it is a property of a relationship rather than of a column. Its
          score reaches a caller entirely through this fallback.

        So this is load-bearing today, not a compatibility shim awaiting
        removal. `tests/unit/common/test_dimension_score_fallback.py` holds
        that line.

        Args:
            run_id: The run to read.

        Returns:
            Dimension to mean score. A dimension nothing measured is absent
            rather than zero: absent means "nothing measured this" and zero
            means "it scored zero", and collapsing the two is the mistake the
            scorecards exist to avoid.

        Example:
            scores = store.average_score_by_dimension("run-001")
        """
        with self._transaction() as conn:
            # One statement, not two. A run-level rollup is the row with
            # neither a table nor a column -- table rollups carry a table
            # name, column scores carry both -- and COALESCE falls back to
            # the average only when no such row exists, which is exactly the
            # pre-F7 runs.
            rows = conn.execute(
                """
                SELECT
                    dimension,
                    COALESCE(
                        MAX(CASE
                            WHEN table_name IS NULL AND column_name IS NULL THEN score
                        END),
                        AVG(score)
                    ) AS mean_score
                FROM run_metrics
                WHERE run_id = ? AND dimension IS NOT NULL
                GROUP BY dimension
                """,
                (run_id,),
            ).fetchall()
        return {str(row["dimension"]): float(row["mean_score"]) for row in rows}

    def _count_issues_by(self, column: str, run_id: str) -> dict[str, int]:
        """Group a run's issues by one of its own columns.

        Args:
            column: ``"severity"`` or ``"dimension"``. Chosen from a closed
                set by the two callers above and never from user input --
                a column name cannot be bound as a parameter, so the only
                safe way to vary one is not to let a caller supply it.
            run_id: The run to count.

        Returns:
            Value to count, absent where there are none.

        Example:
            counts = store._count_issues_by("severity", "run-001")
        """
        if column not in ("severity", "dimension"):
            raise ValueError(
                f"Issues can only be grouped by severity or dimension; got {column!r}."
            )
        with self._transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT {column} AS grouping_value, COUNT(*) AS issue_count
                FROM run_issues
                WHERE run_id = ?
                GROUP BY {column}
                """,
                (run_id,),
            ).fetchall()
        return {str(row["grouping_value"]): int(row["issue_count"]) for row in rows}

    def load_rule_results(self, run_id: str) -> list[dict[str, Any]]:
        """Return one summary per rule evaluated in *run_id*.

        Args:
            run_id: The run to read.

        Returns:
            Plain dicts in rule-name order, each carrying ``run_id``,
            ``rule_name``, ``targets_checked``, ``targets_failed`` and
            ``targets_error``.

        Example:
            summaries = store.load_rule_results("run-001")
        """
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT run_id, rule_name, targets_checked, targets_failed, targets_error
                FROM run_rule_results
                WHERE run_id = ?
                ORDER BY rule_name
                """,
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def load_excluded_tables(self, run_id: str) -> list[dict[str, Any]]:
        """Return the tables *run_id* excluded, each with the reason it did.

        Args:
            run_id: The run to read.

        Returns:
            Plain dicts in (schema, table) order, each carrying ``schema_name``,
            ``table_name`` and ``reason``.  Empty when the run excluded nothing.

        Example:
            excluded = store.load_excluded_tables("run-001")
        """
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT schema_name, table_name, reason
                FROM run_excluded_tables
                WHERE run_id = ?
                ORDER BY schema_name, table_name
                """,
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_table_probes(self, run_id: str, probes: dict[tuple[str, str], str]) -> None:
        """Record one run's change-gate probes, one row per table.

        Args:
            run_id: The run the probes belong to.
            probes: ``(schema, table)`` -> probe value, stringified by the
                caller so the comparison is exact rather than type-coerced.
                Two schemas may hold the same table name; the key carries
                both so the gate cannot confuse them.

        Example:
            store.save_table_probes("run-1", {("", "customers"): "42"})
        """
        with self._transaction() as conn:
            conn.executemany(
                "INSERT INTO run_table_probes"
                " (run_id, schema_name, table_name, probe_value)"
                " VALUES (?, ?, ?, ?)",
                [(run_id, schema, table, value) for (schema, table), value in probes.items()],
            )

    def load_table_probes(self, run_id: str) -> dict[tuple[str, str], str]:
        """Return one run's recorded change-gate probes.

        Args:
            run_id: The run to read.

        Returns:
            ``(schema, table)`` -> probe value; empty when the run recorded
            none, which the gate reads as "unknown, run fully" rather than
            as "nothing changed".

        Example:
            probes = store.load_table_probes("run-1")
        """
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT schema_name, table_name, probe_value FROM run_table_probes"
                " WHERE run_id = ? ORDER BY schema_name, table_name",
                (run_id,),
            ).fetchall()
        return {
            (str(row["schema_name"]), str(row["table_name"])): str(row["probe_value"])
            for row in rows
        }

    def record_alert_sent(self, alert_key: str, run_id: str, sent_at: datetime) -> None:
        """Record one alert's successful delivery for cooldown suppression.

        The audit half of alert suppression (parity DQT-13): a scheduled job
        is a fresh process each run, so the last delivery has to be durable
        for the next run to know whether it is inside the cooldown. One
        upsert per key; called only after a delivery actually succeeded --
        a failed delivery leaves the previous state, so the next run retries
        rather than being suppressed by an alert that never arrived.

        Args:
            alert_key: The alert's identity (action, connection, and
                dimension when grouped).
            run_id: The run whose delivery succeeded.
            sent_at: When the delivery succeeded.

        Example:
            store.record_alert_sent("slack|pg-prod", "run-001", datetime.now(UTC))
        """
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO alert_state (alert_key, last_sent_at, last_run_id)
                VALUES (?, ?, ?)
                ON CONFLICT(alert_key) DO UPDATE SET
                    last_sent_at = excluded.last_sent_at,
                    last_run_id = excluded.last_run_id
                """,
                (alert_key, sent_at.isoformat(), run_id),
            )

    def load_alert_last_sent(self, alert_key: str) -> datetime | None:
        """Return when *alert_key* last delivered successfully, or None.

        ``None`` means the alert has never been sent (or the store predates
        suppression), which is never a reason to suppress: the first delivery
        always goes.

        Args:
            alert_key: The alert's identity.

        Returns:
            The last successful delivery as a timezone-aware datetime when
            the stored stamp is timezone-aware, else naive -- callers compare
            against the same clock that wrote it.

        Raises:
            ValueError: If the stored stamp is not a parseable timestamp --
                corruption is loud, not treated as "never sent".

        Example:
            last = store.load_alert_last_sent("slack|pg-prod")
        """
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT last_sent_at FROM alert_state WHERE alert_key = ?",
                (alert_key,),
            ).fetchone()
        if row is None:
            return None
        return datetime.fromisoformat(str(row["last_sent_at"]))

    def load_metric_history(
        self,
        *,
        schema_name: str | None,
        table_name: str | None,
        column_name: str | None,
        dimension: str | None,
        metric_name: str | None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return one metric's observations across runs, newest first.

        A metric's identity is its scope plus what it measures, which is
        exactly what ``idx_run_metrics_natural_key`` already keys on -- so
        following one over time needed no schema change and no store is
        refused for being old.

        ``COALESCE`` on every nullable part, matching that index: SQLite
        treats NULLs as distinct, so ``column_name = NULL`` matches nothing
        and a table-scoped metric would have no history at all.

        Newest first, matching :meth:`load_rule_history`, so a caller
        reading both is not surprised by one of them.

        Args:
            schema_name: Schema the metric is scoped to, or None.
            table_name: Table the metric is scoped to, or None.
            column_name: Column the metric is scoped to, or None.
            dimension: The quality dimension, or None for a measurement.
            metric_name: The measurement's name, or None for a dimension.
            limit: Most observations to return.

        Returns:
            Rows carrying ``run_id``, ``started_at``, ``score`` and
            ``value``, newest first.

        Example:
            history = store.load_metric_history(
                schema_name="main",
                table_name="people",
                column_name="email",
                dimension="completeness",
                metric_name=None,
            )
        """
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT m.run_id, r.started_at, m.score, m.value
                FROM run_metrics AS m
                JOIN runs AS r ON r.run_id = m.run_id
                WHERE COALESCE(m.schema_name, '') = COALESCE(?, '')
                  AND COALESCE(m.table_name, '')  = COALESCE(?, '')
                  AND COALESCE(m.column_name, '') = COALESCE(?, '')
                  AND COALESCE(m.dimension, '')   = COALESCE(?, '')
                  AND COALESCE(m.metric_name, '') = COALESCE(?, '')
                ORDER BY r.started_at DESC
                LIMIT ?
                """,
                (schema_name, table_name, column_name, dimension, metric_name, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def load_rule_history(self, rule_name: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return one rule's results across runs, newest first.

        Args:
            rule_name: The rule to follow.
            limit: Maximum entries returned.

        Returns:
            Plain dicts carrying the rule's counts plus the run's
            ``started_at``, newest first.

        Example:
            history = store.load_rule_history("not-null-email")
        """
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT r.run_id, r.rule_name, r.targets_checked, r.targets_failed,
                       r.targets_error, runs.started_at
                FROM run_rule_results AS r
                JOIN runs ON runs.run_id = r.run_id
                WHERE r.rule_name = ?
                ORDER BY runs.started_at DESC, r.run_id DESC
                LIMIT ?
                """,
                (rule_name, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def load_runs(
        self,
        connection_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Load run metadata rows, optionally filtered.

        Args:
            connection_id: Filter to runs for a specific connection.  ``None``
                returns runs for all connections.
            status: Filter by run status (``"success"``, ``"failed"``,
                ``"partial"``).  ``None`` returns all statuses.
            limit: Maximum number of rows to return.  Defaults to ``100``.
                Rows are ordered by ``started_at`` descending (newest first).

        Returns:
            A list of plain ``dict`` objects (column name → value).

        Example::

            recent = store.load_runs(connection_id="pg-prod", limit=10)
        """
        clauses: list[str] = []
        params: list[Any] = []
        if connection_id is not None:
            clauses.append("connection_id = ?")
            params.append(connection_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT run_id, connection_id, started_at, ended_at, status, dqt_version
            FROM runs
            {where}
            ORDER BY started_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def load_run(self, run_id: str) -> dict[str, Any] | None:
        """Load one run's metadata row by id, or None when it is not stored.

        The existence question :func:`~dqt.sql.monitoring.compare_runs` has
        to answer before it can diff: a run that was never stored would
        otherwise read as "everything changed", which is a different claim
        from "this run is not here". One indexed lookup by primary key.

        Args:
            run_id: The run whose row to retrieve.

        Returns:
            A plain ``dict`` (column name → value) with the same keys as
            :meth:`load_runs` rows, or ``None`` when no run carries this id.

        Example::

            row = store.load_run("run-001")
        """
        sql = """
            SELECT run_id, connection_id, started_at, ended_at, status, dqt_version
            FROM runs
            WHERE run_id = ?
        """
        with self._transaction() as conn:
            row = conn.execute(sql, (run_id,)).fetchone()
        return dict(row) if row is not None else None

    def load_fleet_summary(self) -> list[dict[str, Any]]:
        """One aggregated-health row per connection, for the fleet view.

        A DBA watching many databases wants "which connections exist and is
        each one healthy", not a flat run list.  This folds ``runs`` into one
        row per ``connection_id``: how many runs it has, how many failed, and
        the newest run's identity and status -- so the fleet screen can show
        health at a glance and link through to the latest run.

        One query (a window pick plus a group count), so the fleet screen
        costs a single round-trip rather than one per connection, and the
        result grows with connections, never with runs.

        Returns:
            Plain dicts ordered by ``connection_id``, each carrying
            ``connection_id``, ``run_count``, ``failed_count``,
            ``latest_run_id``, ``latest_status``, ``latest_started_at`` and
            ``latest_score`` (the newest run's mean run-level rollup, or
            ``None`` when it rolled nothing up).
            Empty when no run has been stored.

        Example:
            fleet = store.load_fleet_summary()
        """
        sql = """
            SELECT
                latest.connection_id AS connection_id,
                latest.run_id        AS latest_run_id,
                latest.status        AS latest_status,
                latest.started_at    AS latest_started_at,
                counts.run_count     AS run_count,
                counts.failed_count  AS failed_count,
                (SELECT AVG(m.score)
                 FROM run_metrics AS m
                 WHERE m.run_id = latest.run_id
                   AND json_extract(m.metadata, '$.scope') = 'run'
                )                     AS latest_score
            FROM (
                SELECT connection_id, run_id, status, started_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY connection_id ORDER BY started_at DESC
                       ) AS rn
                FROM runs
            ) AS latest
            JOIN (
                SELECT connection_id,
                       COUNT(*) AS run_count,
                       SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END)
                           AS failed_count
                FROM runs
                GROUP BY connection_id
            ) AS counts ON counts.connection_id = latest.connection_id
            WHERE latest.rn = 1
            ORDER BY latest.connection_id
        """
        with self._transaction() as conn:
            rows = conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def load_dimension_score_history(self, limit: int = 20) -> list[dict[str, Any]]:
        """Run-level dimension scores for the newest runs, oldest first.

        The sparkline data: one row per (run, dimension) rollup, so a screen
        can draw where each dimension has been moving rather than only where
        it stands. Only ``scope == "run"`` rows qualify -- a column-level
        score would make the line mean one column, not the run.

        One round-trip: a CTE picks the newest runs by ``started_at``, then
        their rollups are read in a single join. The cost grows with the
        window (``limit`` runs), never with the whole store; ``runs`` is
        small by nature -- one row per scheduled run.

        Args:
            limit: How many newest runs to include.  Defaults to ``20``.

        Returns:
            Plain dicts with ``started_at``, ``dimension`` and ``score``,
            oldest first.  Empty when no run has been stored.

        Example:
            history = store.load_dimension_score_history(limit=10)
        """
        sql = """
            WITH recent AS (
                SELECT run_id, started_at
                FROM runs
                ORDER BY started_at DESC
                LIMIT ?
            )
            SELECT recent.started_at AS started_at,
                   m.dimension       AS dimension,
                   m.score           AS score
            FROM run_metrics AS m
            JOIN recent ON recent.run_id = m.run_id
            WHERE json_extract(m.metadata, '$.scope') = 'run'
            ORDER BY recent.started_at
        """
        with self._transaction() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _escape_like(value: str) -> str:
        """Make a user string safe to embed in a ``LIKE`` pattern.

        Search matches substrings literally: a user typing ``100%`` or
        ``a_b`` means the characters, not SQL wildcards. The backslash
        itself is escaped first so it cannot smuggle an escape into the
        pattern; the pattern is used with ``ESCAPE '\\'``.

        Args:
            value: The raw user string.

        Returns:
            The string with ``\\``, ``%`` and ``_`` backslash-escaped.

        Example:
            assert RunStore._escape_like("50%") == "50\\%"
        """
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def search_entities(self, query: str, limit: int = 20) -> dict[str, list[dict[str, Any]]]:
        """Tables, rules and runs whose names match a query, for the search page.

        One connection, three indexed reads: tables come from the union of
        the tables metrics and issues reference (a table with issues but no
        metrics is still a table DQT knows about), rules from the rule
        results, runs from the runs themselves. Every match is a bound
        parameter with LIKE metacharacters escaped, so the search behaves
        like search and not like SQL.

        Args:
            query: The substring to match, case-insensitive for ASCII (the
                engine's LIKE rule).
            limit: Maximum rows per category.

        Returns:
            ``{"tables": [...], "rules": [...], "runs": [...]}`` -- each a
            list of plain dicts, empty when nothing matches.

        Example:
            results = store.search_entities("customers")
        """
        pattern = f"%{self._escape_like(query)}%"
        with self._transaction() as conn:
            tables = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT DISTINCT schema_name, table_name FROM (
                        SELECT schema_name, table_name FROM run_metrics
                        WHERE table_name LIKE ? ESCAPE '\\'
                        UNION
                        SELECT schema_name, table_name FROM run_issues
                        WHERE table_name LIKE ? ESCAPE '\\'
                    )
                    ORDER BY table_name, schema_name
                    LIMIT ?
                    """,
                    (pattern, pattern, limit),
                ).fetchall()
            ]
            rules = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT DISTINCT rule_name FROM run_rule_results
                    WHERE rule_name LIKE ? ESCAPE '\\'
                    ORDER BY rule_name
                    LIMIT ?
                    """,
                    (pattern, limit),
                ).fetchall()
            ]
            runs = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT run_id, started_at, status FROM runs
                    WHERE run_id LIKE ? ESCAPE '\\'
                    ORDER BY started_at DESC
                    LIMIT ?
                    """,
                    (pattern, limit),
                ).fetchall()
            ]
        return {"tables": tables, "rules": rules, "runs": runs}

    def load_table_history(
        self, table_name: str, schema_name: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """The runs that profiled one table, newest first.

        The dossier's backbone: which runs touched this table, so the page
        can show its history and pick the newest one for the column
        statistics. One ``EXISTS`` subquery, riding the run_metrics
        identity index; the runs table is small by nature -- one row per
        scheduled run.

        Args:
            table_name: The table to follow.
            schema_name: Narrow to one schema; ``None`` follows the name
                across schemas.
            limit: Maximum runs to return.

        Returns:
            Plain dicts (``run_id``, ``started_at``, ``status``), newest
            first.  Empty when no stored run profiled the table.

        Example:
            history = store.load_table_history("customers", schema_name="main")
        """
        exists_sql = (
            "EXISTS (SELECT 1 FROM run_metrics AS m WHERE m.run_id = r.run_id AND m.table_name = ?"
        )
        params: list[Any] = [table_name]
        if schema_name is not None:
            exists_sql += " AND m.schema_name = ?"
            params.append(schema_name)
        exists_sql += ")"
        sql = f"""
            SELECT r.run_id, r.started_at, r.status
            FROM runs AS r
            WHERE {exists_sql}
            ORDER BY r.started_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def load_issue_groups(self, run_id: str) -> list[dict[str, Any]]:
        """One run's issues, grouped by scope and severity, with counts.

        The aggregated view's feed: a run with four thousand issues is
        usually a few dozen problems wearing many coats, and GROUP BY does
        the folding in the database -- the query returns one row per group,
        never one per issue, so the evidence-bound rule holds for
        aggregation too. ``MIN(message)`` is a deterministic representative:
        the lexicographically first message of the group, standing in for
        "an example of this problem".

        Args:
            run_id: The run whose issues to group.

        Returns:
            Plain dicts (``schema_name``, ``table_name``, ``column_name``,
            ``dimension``, ``severity``, ``issue_count``,
            ``sample_message``), most populous first.  Empty when the run
            has no issues.

        Example:
            groups = store.load_issue_groups("run-001")
        """
        sql = """
            SELECT schema_name, table_name, column_name, dimension, severity,
                   COUNT(*) AS issue_count,
                   MIN(message) AS sample_message
            FROM run_issues
            WHERE run_id = ?
            GROUP BY schema_name, table_name, column_name, dimension, severity
            ORDER BY issue_count DESC
        """
        with self._transaction() as conn:
            rows = conn.execute(sql, (run_id,)).fetchall()
        return [dict(r) for r in rows]

    def load_metrics(
        self,
        run_id: str,
        table_name: str | None = None,
        dimension: str | None = None,
    ) -> list[dict[str, Any]]:
        """Load metric rows for a specific run, optionally filtered.

        Args:
            run_id: The pipeline run whose metrics to retrieve.
            table_name: Filter to metrics for a specific table.  ``None``
                returns metrics for all tables.
            dimension: Filter to a specific DQ dimension (e.g.
                ``"completeness"``).  ``None`` returns all dimensions.

        Returns:
            A list of plain ``dict`` objects (column name → value), with
            ``metadata`` deserialized from JSON to a ``dict``.

        Example::

            metrics = store.load_metrics("run-001", dimension="completeness")
        """
        clauses: list[str] = ["run_id = ?"]
        params: list[Any] = [run_id]
        if table_name is not None:
            clauses.append("table_name = ?")
            params.append(table_name)
        if dimension is not None:
            clauses.append("dimension = ?")
            params.append(dimension)
        where = "WHERE " + " AND ".join(clauses)
        sql = f"""
            SELECT run_id, schema_name, table_name, column_name, metric_name,
                   dimension, score, value, metadata
            FROM run_metrics
            {where}
            ORDER BY schema_name, table_name, column_name, dimension
        """
        with self._transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = []
        for r in rows:
            row = dict(r)
            row["metadata"] = json.loads(row["metadata"] or "{}")
            result.append(row)
        return result

    def load_issues(
        self,
        run_id: str,
        severity: str | None = None,
        table_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Load issue rows for a specific run, optionally filtered.

        Args:
            run_id: The pipeline run whose issues to retrieve.
            severity: Filter to a specific severity level
                (``"info"``, ``"warning"``, ``"error"``, ``"critical"``).
                ``None`` returns all severities.
            table_name: Filter to issues for a specific table.  ``None``
                returns issues for all tables.

        Returns:
            A list of plain ``dict`` objects (column name → value), with
            ``evidence`` deserialized from JSON to a ``dict``.

        Example::

            critical = store.load_issues("run-001", severity="critical")
        """
        clauses: list[str] = ["run_id = ?"]
        params: list[Any] = [run_id]
        if severity is not None:
            clauses.append("severity = ?")
            params.append(severity)
        if table_name is not None:
            clauses.append("table_name = ?")
            params.append(table_name)
        where = "WHERE " + " AND ".join(clauses)
        sql = f"""
            SELECT issue_id, run_id, schema_name, table_name, column_name,
                   dimension, severity, message, evidence, rule_name
            FROM run_issues
            {where}
            ORDER BY severity DESC, table_name, column_name
        """
        with self._transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = []
        for r in rows:
            row = dict(r)
            row["evidence"] = json.loads(row["evidence"] or "{}")
            result.append(row)
        return result

    # ------------------------------------------------------------------
    # Private mapping helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Cleansing plans and their logs (DQT-05)
    # ------------------------------------------------------------------

    def save_cleansing_plan(self, plan: Any) -> None:
        """Persist a cleansing plan and the change set it computed.

        Args:
            plan: The CleansingPlan to store.

        Returns:
            None.

        Example:
            store.save_cleansing_plan(plan)
        """
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cleansing_plans
                    (plan_id, run_id, connection_id, configs, changes,
                     fingerprint, created_at, applied_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.plan_id,
                    plan.run_id,
                    plan.connection_id,
                    json.dumps([asdict(c) for c in plan.configs]),
                    json.dumps([asdict(c) for c in plan.changes], default=str),
                    plan.fingerprint,
                    plan.created_at.isoformat(),
                    plan.applied_at.isoformat() if plan.applied_at else None,
                ),
            )

    def load_cleansing_plan(self, plan_id: str) -> Any:
        """Load a cleansing plan by its identifier.

        Args:
            plan_id: Plan to load.

        Returns:
            The CleansingPlan, or None if no such plan exists.

        Example:
            plan = store.load_cleansing_plan("plan-abc")
        """
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM cleansing_plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
        if row is None:
            return None
        return CleansingPlan(
            plan_id=row["plan_id"],
            run_id=row["run_id"],
            connection_id=row["connection_id"],
            configs=[CleansingConfig(**c) for c in json.loads(row["configs"])],
            changes=[CleansingLog(**c) for c in json.loads(row["changes"])],
            fingerprint=row["fingerprint"],
            created_at=datetime.fromisoformat(row["created_at"]),
            applied_at=(datetime.fromisoformat(row["applied_at"]) if row["applied_at"] else None),
        )

    def save_cleansing_log(self, plan_id: str, changes: Any, applied_at: Any) -> None:
        """Persist the per-row log written when a plan was applied.

        The before-values stored here are what :func:`~dqt.sql.cleansing.revert`
        replays. Without them the log would be an audit trail only -- the
        distinction ``CONVENTIONS-DQT.md`` section 1 S4 insists on.

        Args:
            plan_id: Plan the log belongs to.
            changes: CleansingLog entries that were applied.
            applied_at: When they were applied.

        Returns:
            None.

        Example:
            store.save_cleansing_log(plan.plan_id, plan.changes, applied_at)
        """
        with self._transaction() as conn:
            conn.executemany(
                """
                INSERT INTO cleansing_log
                    (plan_id, operation, schema_name, table_name, column_name,
                     row_key, before_value, after_value, logged_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        plan_id,
                        change.operation,
                        change.schema_name,
                        change.table_name,
                        change.column_name,
                        json.dumps(change.row_key),
                        # JSON, not raw. deduplicate's before_value is the
                        # whole deleted row as a dict, which sqlite3 cannot
                        # store at all; standardize's is a string, which it
                        # could -- so writing raw worked for one operation and
                        # silently excluded the other.
                        json.dumps(change.before_value),
                        json.dumps(change.after_value),
                        applied_at.isoformat(),
                    )
                    for change in changes
                ],
            )

    def load_cleansing_log(self, plan_id: str) -> list[dict[str, Any]]:
        """Load the per-row log written when a plan was applied.

        Args:
            plan_id: Plan whose log to read.

        Returns:
            One dict per changed row, oldest first.

        Example:
            entries = store.load_cleansing_log("plan-abc")
        """
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM cleansing_log WHERE plan_id = ? ORDER BY id", (plan_id,)
            ).fetchall()
        return [
            dict(row)
            | {
                "row_key": json.loads(row["row_key"]),
                "before_value": json.loads(row["before_value"]),
                "after_value": json.loads(row["after_value"]),
            }
            for row in rows
        ]

    def mark_cleansing_plan_applied(self, plan_id: str, applied_at: Any) -> None:
        """Record that a plan has been executed.

        Args:
            plan_id: Plan that ran.
            applied_at: When it ran.

        Returns:
            None.

        Example:
            store.mark_cleansing_plan_applied(plan.plan_id, applied_at)
        """
        with self._transaction() as conn:
            conn.execute(
                "UPDATE cleansing_plans SET applied_at = ? WHERE plan_id = ?",
                (applied_at.isoformat(), plan_id),
            )

    @staticmethod
    def _metric_row(run_id: str, metric: DQMetric) -> tuple[Any, ...]:
        """Map a DQMetric dataclass to a parameter tuple for run_metrics INSERT.

        ``metadata`` is serialized with ``default=str`` as defence in depth
        (`NEW-AF`): the profiler already turns a raw driver value (a
        ``Decimal``, a date, raw bytes, a UUID) into a JSON-native one before
        it ever reaches a ``DQMetric``, but this is the last point before a
        write, and the failure this guards against is severe -- before
        `NEW-AF`, ``json.dumps(metric.metadata)`` with no ``default`` raised
        ``TypeError`` here, inside the one transaction that persists a
        completed run, so nothing was stored and no report was written even
        though every stage had already succeeded. ``default=str`` cannot
        misrepresent a value silently: every branch above already reduces a
        value to something JSON-native, so this only ever fires for a future
        producer that forgot to, and it fires as a readable string rather
        than a crash that discards an otherwise-successful run.
        """
        return (
            run_id,
            metric.schema_name,
            metric.table_name,
            metric.column_name,
            metric.dimension,
            metric.metric_name,
            metric.score,
            metric.value,
            json.dumps(metric.metadata, default=str),
        )

    @staticmethod
    def _issue_row(issue: DQIssue) -> tuple[Any, ...]:
        """Map a DQIssue dataclass to a parameter tuple for run_issues INSERT."""
        return (
            issue.issue_id,
            issue.run_id,
            issue.schema_name,
            issue.table_name,
            issue.column_name,
            issue.dimension,
            issue.severity,
            issue.message,
            # default=str: the NEW-AF defence, extended to the issue path.
            # The rules engine coerces reconciliation evidence at the source,
            # but a future producer that forgets must degrade to a readable
            # string, not raise inside the one transaction that persists a
            # completed run.
            json.dumps(issue.evidence, default=str),
            issue.rule_name,
        )


# ---------------------------------------------------------------------------
# Public re-exports
# ---------------------------------------------------------------------------

__all__ = ["RunStore"]
