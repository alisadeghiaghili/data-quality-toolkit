"""
Unit tests for dqt.sql.pipeline.DQTPipeline.

All tests use a SQLite in-memory-style file DB (tmp_path) to avoid
external dependencies. Tests cover the full pipeline.run() flow,
stage isolation, and RunStore persistence.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dqt.common.models import ConnectionConfig, DQPipelineConfig
from dqt.common.storage import RunStore
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.schema_discovery import DiscoveredTable

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def small_db(make_sqlite_db) -> str:
    """Create a small SQLite DB with two tables and return its file DSN."""
    db_file = make_sqlite_db(
        "test_pipeline.db",
        """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            email TEXT,
            name TEXT NOT NULL
        );
        INSERT INTO customers VALUES (1, 'alice@example.com', 'Alice');
        INSERT INTO customers VALUES (2, NULL, 'Bob');  -- NULL email
        INSERT INTO customers VALUES (3, 'carol@example.com', 'Carol');

        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL,
            amount REAL
        );
        INSERT INTO orders VALUES (1, 1, 99.9);
        INSERT INTO orders VALUES (2, 2, -5.0);
        INSERT INTO orders VALUES (3, 3, 200.0);
        """,
    )
    return f"sqlite:///{db_file}"


@pytest.fixture
def pipeline(small_db: str, tmp_path: Path) -> DQTPipeline:
    """Return a configured DQTPipeline against the small test DB."""
    conn_cfg = ConnectionConfig(id="test-sqlite", dsn=small_db)
    pipe_cfg = DQPipelineConfig(connection_id="test-sqlite")
    return DQTPipeline(
        connection_config=conn_cfg,
        pipeline_config=pipe_cfg,
        store_path=tmp_path / "runs.db",
        report_dir=tmp_path,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDQTPipelineRun:
    def test_run_returns_result_and_report(self, pipeline, tmp_path):
        result, report_path = pipeline.run()
        assert result.status == "success"
        assert report_path.exists()
        assert report_path.suffix == ".html"

    def test_run_id_is_unique(self, pipeline, tmp_path):
        r1, _ = pipeline.run()
        r2, _ = pipeline.run()
        assert r1.run_id != r2.run_id

    def test_tables_discovered(self, pipeline):
        result, _ = pipeline.run()
        table_names = {t.split(".")[-1] for t in result.tables}
        assert "customers" in table_names
        assert "orders" in table_names

    def test_metrics_populated(self, pipeline):
        result, _ = pipeline.run()
        assert len(result.metrics) > 0
        dimensions = {m.dimension for m in result.metrics}
        assert "completeness" in dimensions

    def test_issues_detected(self, pipeline):
        """Completeness diagnostics should flag the NULL email in customers."""
        result, _ = pipeline.run()
        # NULL email in customers should produce at least one completeness issue
        completeness_issues = [i for i in result.issues if i.dimension == "completeness"]
        assert len(completeness_issues) > 0

    def test_metric_thresholds_raise_an_issue_when_a_score_falls_below(self, small_db, tmp_path):
        """A run-level completeness under its floor raises a threshold issue."""
        conn_cfg = ConnectionConfig(id="test", dsn=small_db)
        pipe_cfg = DQPipelineConfig(connection_id="test", metric_thresholds={"completeness": 0.99})
        pipeline = DQTPipeline(
            connection_config=conn_cfg,
            pipeline_config=pipe_cfg,
            store_path=tmp_path / "threshold_runs.db",
            report_dir=tmp_path,
        )
        result, _ = pipeline.run()
        threshold = [i for i in result.issues if i.issue_id.endswith(":threshold")]
        assert len(threshold) == 1
        assert threshold[0].dimension == "completeness"
        assert threshold[0].severity == "error"
        assert threshold[0].evidence["threshold"] == 0.99
        assert threshold[0].evidence["score"] < 0.99

    def test_run_persisted_to_store(self, pipeline, tmp_path):
        result, _ = pipeline.run()
        store = RunStore(db_path=tmp_path / "runs.db")
        runs = store.load_runs()
        assert any(r["run_id"] == result.run_id for r in runs)

    def test_metrics_persisted(self, pipeline, tmp_path):
        result, _ = pipeline.run()
        store = RunStore(db_path=tmp_path / "runs.db")
        metrics = store.load_metrics(result.run_id)
        assert len(metrics) == len(result.metrics)

    def test_schema_filter_excludes_tables(self, small_db, tmp_path):
        conn_cfg = ConnectionConfig(id="test", dsn=small_db)
        pipe_cfg = DQPipelineConfig(
            connection_id="test",
            include_tables=["customers"],
        )
        pipeline = DQTPipeline(
            connection_config=conn_cfg,
            pipeline_config=pipe_cfg,
            store_path=tmp_path / "filtered_runs.db",
            report_dir=tmp_path,
        )
        result, _ = pipeline.run()
        table_names = {t.split(".")[-1] for t in result.tables}
        assert "customers" in table_names
        assert "orders" not in table_names

    def test_report_contains_run_id(self, pipeline, tmp_path):
        result, report_path = pipeline.run()
        html = report_path.read_text(encoding="utf-8")
        assert result.run_id in html


class TestChangeGate:
    """``only_if_changed``: the probe decides whether the run has work."""

    @staticmethod
    def _pipeline(small_db: str, tmp_path: Path) -> DQTPipeline:
        return DQTPipeline(
            ConnectionConfig(id="gate", dsn=small_db),
            DQPipelineConfig(
                connection_id="gate",
                only_if_changed=True,
                change_probe_column="id",
            ),
            store_path=tmp_path / "gate_runs.db",
            report_dir=tmp_path / "reports",
        )

    def test_the_first_run_profiles_even_with_the_gate(self, small_db, tmp_path):
        """Absence of a previous probe is unknown, never unchanged."""
        result, _ = self._pipeline(small_db, tmp_path).run()

        assert result.status == "success"
        assert result.tables

    def test_unchanged_data_skips_the_full_run(self, small_db, tmp_path):
        pipeline = self._pipeline(small_db, tmp_path)
        first, _ = pipeline.run()
        assert first.tables

        second, _ = pipeline.run()

        assert second.status == "success"
        assert second.tables == {}
        assert second.schemas == []

    def test_added_data_runs_fully_again(self, small_db, tmp_path):
        pipeline = self._pipeline(small_db, tmp_path)
        pipeline.run()

        db_file = small_db[len("sqlite:///") :]
        with sqlite3.connect(db_file) as conn:
            conn.execute("INSERT INTO customers VALUES (99, 'new@example.com', 'New')")
            conn.commit()

        third, _ = pipeline.run()

        assert third.tables

    def test_probe_tables_without_a_column_probes_nothing(self, small_db, tmp_path):
        """The guard answers the caller that bypasses run()."""
        pipeline = DQTPipeline(
            ConnectionConfig(id="gate", dsn=small_db),
            DQPipelineConfig(connection_id="gate"),
            store_path=tmp_path / "gate_runs.db",
            report_dir=tmp_path / "reports",
        )

        assert pipeline._probe_tables([]) == {}

    def test_a_previous_run_without_probes_runs_fully(self, small_db, tmp_path):
        """The previous run predates the gate: unknown, never unchanged."""
        plain = DQTPipeline(
            ConnectionConfig(id="gate", dsn=small_db),
            DQPipelineConfig(connection_id="gate"),
            store_path=tmp_path / "gate_runs.db",
            report_dir=tmp_path / "reports",
        )
        plain.run()

        result, _ = self._pipeline(small_db, tmp_path).run()

        assert result.tables

    def test_a_skip_whose_persist_fails_reports_failed(self, small_db, tmp_path, monkeypatch):
        """A skip is still a run: if persisting it fails, the run says so."""
        pipeline = self._pipeline(small_db, tmp_path)
        pipeline.run()

        def boom(result):
            raise RuntimeError("persist broke")

        monkeypatch.setattr(pipeline, "_persist", boom)

        second, _ = pipeline.run()

        assert second.status == "failed"
        assert second.stage_errors[0].stage == "persist"


class TestTableGlobFiltering:
    """``include_tables`` / ``exclude_tables`` accept glob patterns, not only exact names.

    A DBA parking scratch tables writes ``tmp_*``, not every name by hand.
    Matching goes through :func:`fnmatch.fnmatchcase`, so a pattern without a
    wildcard is an exact, case-sensitive name -- exactly what these filters did
    before patterns existed.
    """

    @staticmethod
    def _tables_after_run(dsn: str, pipe_cfg: DQPipelineConfig, tmp_path: Path) -> set[str]:
        """Run the pipeline and return the unqualified names of the tables it kept."""
        pipeline = DQTPipeline(
            connection_config=ConnectionConfig(id=pipe_cfg.connection_id, dsn=dsn),
            pipeline_config=pipe_cfg,
            store_path=tmp_path / "glob_runs.db",
            report_dir=tmp_path,
        )
        result, _ = pipeline.run()
        return {t.split(".")[-1] for t in result.tables}

    def test_exclude_glob_skips_matching_tables(self, make_sqlite_db, tmp_path):
        db = make_sqlite_db(
            "glob_exclude.db",
            """
            CREATE TABLE orders (id INTEGER PRIMARY KEY);
            CREATE TABLE customers (id INTEGER PRIMARY KEY);
            CREATE TABLE tmp_log (id INTEGER PRIMARY KEY);
            CREATE TABLE tmp_audit (id INTEGER PRIMARY KEY);
            """,
        )
        cfg = DQPipelineConfig(connection_id="test-glob", exclude_tables=["tmp_*"])
        names = self._tables_after_run(f"sqlite:///{db}", cfg, tmp_path)
        assert "tmp_log" not in names
        assert "tmp_audit" not in names
        assert "orders" in names
        assert "customers" in names

    def test_include_glob_selects_matching_tables(self, make_sqlite_db, tmp_path):
        db = make_sqlite_db(
            "glob_include.db",
            """
            CREATE TABLE orders (id INTEGER PRIMARY KEY);
            CREATE TABLE orders_2024 (id INTEGER PRIMARY KEY);
            CREATE TABLE customers (id INTEGER PRIMARY KEY);
            """,
        )
        cfg = DQPipelineConfig(connection_id="test-glob", include_tables=["orders*"])
        names = self._tables_after_run(f"sqlite:///{db}", cfg, tmp_path)
        assert "orders" in names
        assert "orders_2024" in names
        assert "customers" not in names

    def test_exact_name_still_excludes(self, make_sqlite_db, tmp_path):
        db = make_sqlite_db(
            "glob_exact.db",
            """
            CREATE TABLE orders (id INTEGER PRIMARY KEY);
            CREATE TABLE customers (id INTEGER PRIMARY KEY);
            """,
        )
        cfg = DQPipelineConfig(connection_id="test-glob", exclude_tables=["orders"])
        names = self._tables_after_run(f"sqlite:///{db}", cfg, tmp_path)
        assert "orders" not in names
        assert "customers" in names

    def test_glob_matching_is_case_sensitive(self, make_sqlite_db, tmp_path):
        db = make_sqlite_db(
            "glob_case.db",
            """
            CREATE TABLE tmp_log (id INTEGER PRIMARY KEY);
            """,
        )
        cfg = DQPipelineConfig(connection_id="test-glob", exclude_tables=["TMP_*"])
        names = self._tables_after_run(f"sqlite:///{db}", cfg, tmp_path)
        assert "tmp_log" in names


class TestExclusionVisibility:
    """A run records which tables it skipped, and why.

    Without this, a DBA who set ``exclude_tables: [tmp_*]`` cannot tell whether
    the pattern caught fifty tables or none -- the excluded ones simply vanish
    from the result.  Recording them turns a silent filter into an auditable one.
    """

    def test_excluded_tables_are_recorded_with_a_reason(self, make_sqlite_db, tmp_path) -> None:
        """exclude_tables skips tmp_* and the run says so, per table."""
        db = make_sqlite_db(
            "excl_visibility.db",
            """
            CREATE TABLE orders (id INTEGER PRIMARY KEY);
            CREATE TABLE customers (id INTEGER PRIMARY KEY);
            CREATE TABLE tmp_log (id INTEGER PRIMARY KEY);
            CREATE TABLE tmp_audit (id INTEGER PRIMARY KEY);
            """,
        )
        pipeline = DQTPipeline(
            ConnectionConfig(id="t", dsn=f"sqlite:///{db}"),
            DQPipelineConfig(connection_id="t", exclude_tables=["tmp_*"]),
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path,
        )
        result, _ = pipeline.run()
        excluded = {e.table_name: e.reason for e in result.excluded_tables}
        assert "tmp_log" in excluded
        assert "tmp_audit" in excluded
        assert "orders" not in excluded
        assert "customers" not in excluded
        assert "exclude_tables" in excluded["tmp_log"]

    def test_include_schemas_records_a_reason_for_each_dropped_table(self) -> None:
        """Tables in a schema outside include_schemas are excluded, with a reason.

        Driven at the filter level rather than through ``run()``: giving SQLite a
        second schema means ATTACHing a database, and the filtering decision --
        what to keep and what to record as dropped -- is what this pins.
        """
        pipeline = DQTPipeline(
            ConnectionConfig(id="t", dsn="sqlite:///:memory:"),
            DQPipelineConfig(connection_id="t", include_schemas=["warehouse"]),
        )
        kept = pipeline._filter_tables(
            [
                DiscoveredTable(schema_name="warehouse", table_name="orders", columns=[]),
                DiscoveredTable(schema_name="staging", table_name="logs", columns=[]),
            ]
        )
        assert [t.table_name for t in kept] == ["orders"]
        excluded = {e.table_name: e.reason for e in pipeline._excluded_tables}
        assert "logs" in excluded
        assert "include_schemas" in excluded["logs"]

    def test_exclude_schemas_records_a_reason_for_each_dropped_table(self) -> None:
        """Tables in a schema listed in exclude_schemas are excluded, with a reason."""
        pipeline = DQTPipeline(
            ConnectionConfig(id="t", dsn="sqlite:///:memory:"),
            DQPipelineConfig(connection_id="t", exclude_schemas=["staging"]),
        )
        kept = pipeline._filter_tables(
            [
                DiscoveredTable(schema_name="main", table_name="orders", columns=[]),
                DiscoveredTable(schema_name="staging", table_name="logs", columns=[]),
            ]
        )
        assert [t.table_name for t in kept] == ["orders"]
        excluded = {e.table_name: e.reason for e in pipeline._excluded_tables}
        assert "logs" in excluded
        assert "exclude_schemas" in excluded["logs"]


class TestDQTPipelineStages:
    def test_discover_schema_returns_tables(self, pipeline):
        tables = pipeline.discover_schema()
        names = [t.table_name for t in tables]
        assert "customers" in names
        assert "orders" in names

    def test_profile_data_returns_profiles(self, pipeline):
        tables = pipeline.discover_schema()
        profiles = pipeline.profile_data(tables)
        assert len(profiles) > 0
        assert all(hasattr(p, "table_name") for p in profiles)

    def test_run_diagnostics_returns_issues_list(self, pipeline):
        tables = pipeline.discover_schema()
        profiles = pipeline.profile_data(tables)
        issues = pipeline.run_diagnostics(profiles, run_id="unit-test")
        assert isinstance(issues, list)


# ---------------------------------------------------------------------------
# NEW-B: run() can report failure
# ---------------------------------------------------------------------------


class TestRunReportsFailure:
    """`run()` hardcoded ``status = "success"`` and wrapped no stage.

    Verified against the unfixed code before writing these: pointing the
    pipeline at an unopenable DSN raises ``sqlite3.OperationalError`` straight
    out of ``run()``. Nothing is persisted, so ``runs.status`` could only ever
    hold ``"success"`` -- the value is not a report, it is a constant.

    `ENGINEERING-STANDARDS.md` §1.6 calls returning a non-failure on failure a
    silent-failure defect. This is the aggravated form: it returns a
    *positive* signal, or nothing at all.

    This has to land before `DQT-06`. An exit code derived from a status that
    is always ``"success"`` is not a contract.
    """

    def test_discovery_failure_is_reported_not_raised(self, tmp_path: Path) -> None:
        """An unopenable database yields ``failed``, not a traceback.

        A caller scripting DQT needs the run to come back so it can read the
        status. An exception escaping ``run()`` forces every caller to
        reimplement the same try/except and invent its own vocabulary for what
        went wrong.
        """
        conn_cfg = ConnectionConfig(id="x", dsn=f"sqlite:///{tmp_path}/missing/nope.db")
        pipeline = DQTPipeline(
            conn_cfg,
            DQPipelineConfig(connection_id="x"),
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path,
        )

        result, _ = pipeline.run()

        assert result.status == "failed"
        assert any("discover_schema" in error.stage for error in result.stage_errors)

    def test_a_failed_run_is_still_persisted(self, tmp_path: Path) -> None:
        """The failure reaches the store, which is the point of recording it.

        Today the exception escapes before persistence, so a failed run leaves
        no trace at all -- monitoring cannot see it, and a trend built on
        ``runs`` silently omits every run that broke.
        """
        store_path = tmp_path / "runs.db"
        conn_cfg = ConnectionConfig(id="x", dsn=f"sqlite:///{tmp_path}/missing/nope.db")
        pipeline = DQTPipeline(
            conn_cfg,
            DQPipelineConfig(connection_id="x"),
            store_path=store_path,
            report_dir=tmp_path,
        )

        result, _ = pipeline.run()

        runs = RunStore(db_path=store_path).load_runs()
        assert [r["status"] for r in runs] == ["failed"]
        assert runs[0]["run_id"] == result.run_id

    def test_a_missing_rule_file_downgrades_to_partial(
        self, tmp_path: Path, make_sqlite_db
    ) -> None:
        """A rule file that is not there makes the run ``partial``, not ``success``.

        Settled 2026-08-19: not ``failed``, because the checks that could run
        did run; not silent, because a run that skipped half its rules and
        reported success is exactly the false clean bill of health `NEW-H`
        was about. Today ``apply_rules`` suppresses ``FileNotFoundError``
        per file and says nothing.
        """
        db_file = make_sqlite_db("d.db", "CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1);")
        conn_cfg = ConnectionConfig(id="x", dsn=f"sqlite:///{db_file}")
        pipeline = DQTPipeline(
            conn_cfg,
            DQPipelineConfig(connection_id="x", rule_files=[str(tmp_path / "not-there.yaml")]),
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path,
        )

        result, _ = pipeline.run()

        assert result.status == "partial"
        assert any("not-there.yaml" in error.message for error in result.stage_errors)

    def test_a_clean_run_is_still_success(self, tmp_path: Path, make_sqlite_db) -> None:
        """The happy path is unchanged.

        Error capture that also changed the meaning of a good run would be a
        worse defect than the one it fixes.
        """
        db_file = make_sqlite_db("d.db", "CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1);")
        conn_cfg = ConnectionConfig(id="x", dsn=f"sqlite:///{db_file}")
        pipeline = DQTPipeline(
            conn_cfg,
            DQPipelineConfig(connection_id="x"),
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path,
        )

        result, _ = pipeline.run()

        assert result.status == "success"
        assert result.stage_errors == []


class TestAFailingFacetDegradesTheRunRatherThanKillingIt:
    """Stages 1-3 are a chain; stage 4 onward is a set of independent facets.

    ``run()`` wrapped discovery, profiling and diagnostics in per-stage
    ``try/except`` and let everything after them run bare. That is the wrong
    shape for the second group: a facet that raises says nothing about the
    facets around it, so propagating it throws away a run that discovered,
    profiled and diagnosed correctly.

    It also contradicted the CLI, which documents ``run()`` as reporting
    rather than raising and maps an escape to ``INTERNAL_ERROR``. The concrete
    trigger was real: the missingness facet built SQLite/PostgreSQL-shaped SQL
    (a ``||`` concatenation and a trailing ``LIMIT``), so enabling it against
    SQL Server raised inside ``run()`` and turned one optional facet into a
    dead run.
    """

    @staticmethod
    def _pipeline(tmp_path: Path, db_file: Path, **config: object) -> DQTPipeline:
        """Build a pipeline over *db_file* with extra pipeline config.

        Args:
            tmp_path: Where the store and report go.
            db_file: The seeded database.
            **config: Keyword arguments for :class:`DQPipelineConfig`.

        Returns:
            A configured pipeline.

        Example:
            pipeline = _pipeline(tmp_path, db_file)
        """
        return DQTPipeline(
            ConnectionConfig(id="x", dsn=f"sqlite:///{db_file}"),
            DQPipelineConfig(connection_id="x", **config),  # type: ignore[arg-type]
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path,
        )

    def test_a_raising_facet_does_not_escape_run(self, tmp_path: Path, make_sqlite_db) -> None:
        """The run comes back, which is what a scripting caller needs.

        An exception escaping forces every caller to reimplement the same
        try/except and invent its own vocabulary for what went wrong.
        """
        db_file = make_sqlite_db("d.db", "CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1);")

        def boom(*_args: object, **_kwargs: object) -> list[object]:
            raise RuntimeError("facet exploded")

        monkey = _BrokenFacet("check_missingness_patterns", boom)
        with monkey:
            result, _ = self._pipeline(tmp_path, db_file).run()

        assert result.status == "partial"
        assert any(error.stage == "check_missingness_patterns" for error in result.stage_errors)

    def test_the_other_facets_still_report(self, tmp_path: Path, make_sqlite_db) -> None:
        """A degraded run is still an answer, not a null.

        The facets that did run must keep their findings: reporting nothing
        because one sibling broke would hide real problems behind the failure.
        """
        db_file = make_sqlite_db(
            "d.db",
            "CREATE TABLE t (id INTEGER, email TEXT);INSERT INTO t VALUES (1, NULL), (2, NULL);",
        )

        def boom(*_args: object, **_kwargs: object) -> list[object]:
            raise RuntimeError("facet exploded")

        with _BrokenFacet("check_missingness_patterns", boom):
            result, _ = self._pipeline(tmp_path, db_file).run()

        # Diagnostics ran before the broken facet and their findings survive.
        assert any("email" in issue.message for issue in result.issues)

    def test_a_broken_facet_is_persisted_as_partial(self, tmp_path: Path, make_sqlite_db) -> None:
        """The degraded status reaches the store, or monitoring cannot see it.

        A trend built on ``runs`` that omits degraded runs silently reads as
        "nothing changed", which is the false clean bill of health `NEW-B`
        exists to stop.
        """
        db_file = make_sqlite_db("d.db", "CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1);")
        store_path = tmp_path / "runs.db"

        def boom(*_args: object, **_kwargs: object) -> list[object]:
            raise RuntimeError("facet exploded")

        pipeline = DQTPipeline(
            ConnectionConfig(id="x", dsn=f"sqlite:///{db_file}"),
            DQPipelineConfig(connection_id="x"),
            store_path=store_path,
            report_dir=tmp_path,
        )
        with _BrokenFacet("check_missingness_patterns", boom):
            result, _ = pipeline.run()

        runs = RunStore(db_path=store_path).load_runs()
        assert [r["status"] for r in runs] == ["partial"]
        assert runs[0]["run_id"] == result.run_id


class _BrokenFacet:
    """Context manager that makes one pipeline method raise.

    Args:
        name: The :class:`~dqt.sql.pipeline.DQTPipeline` method to break.
        replacement: What to raise in its place.

    Example:
        with _BrokenFacet("check_missingness_patterns", boom):
            ...
    """

    def __init__(self, name: str, replacement: object) -> None:
        self._name = name
        self._replacement = replacement
        self._original: object = None

    def __enter__(self) -> _BrokenFacet:
        self._original = getattr(DQTPipeline, self._name)
        setattr(DQTPipeline, self._name, self._replacement)
        return self

    def __exit__(self, *_exc_info: object) -> None:
        if self._original is not None:
            setattr(DQTPipeline, self._name, self._original)


class TestPersistenceIsStrictAndContained:
    """NEW-Y end to end: the store refuses, the run reports, nothing is silent.

    Two halves of one contract. ``save_run`` raises on a constraint violation
    instead of dropping the row (the storage-level tests live in
    ``test_storage.py``); the pipeline must not turn that into a crash —
    ``run()`` reports rather than raises (the CLI contract), so the failure
    is contained as a named stage error, the status reads ``failed``, and the
    HTML report still renders so the DBA can see what happened.
    """

    def _pipeline(
        self, tmp_path: Path, db_file: str, rule_files: list[str] | None = None
    ) -> DQTPipeline:
        """Build a DQTPipeline over *db_file* with a temp store and report dir.

        Args:
            tmp_path: Base directory for the store and report outputs.
            db_file: SQLite file DSN path.
            rule_files: Optional rule-file paths for the pipeline config.

        Returns:
            The configured pipeline.

        Example:
            pipe = self._pipeline(tmp_path, db_file)
        """
        return DQTPipeline(
            ConnectionConfig(id="t", dsn=f"sqlite:///{db_file}"),
            DQPipelineConfig(connection_id="t", rule_files=rule_files or []),
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path,
        )

    def test_a_persistence_failure_is_reported_as_a_failed_run(
        self, tmp_path: Path, make_sqlite_db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save the store refuses ends the run as failed — with a report.

        Hand-built failure, hand-built expectation: the save raises
        ``IntegrityError`` naming the CHECK it violated; ``run()`` must not
        propagate it, must name the stage, must read ``failed`` (a stage that
        could not run at all fails the run), and must still write the report.
        """
        db_file = make_sqlite_db(
            "persist-fail.db",
            "CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT);",
        )

        def refuse(_store: RunStore, _result: object) -> None:
            raise sqlite3.IntegrityError(
                "CHECK constraint failed: dimension IN ('completeness', ...)"
            )

        monkeypatch.setattr(RunStore, "save_run", refuse)

        result, report_path = self._pipeline(tmp_path, db_file).run()

        assert result.status == "failed"
        persist_errors = [e for e in result.stage_errors if e.stage == "persist"]
        assert persist_errors, f"no persist stage error: {result.stage_errors}"
        assert "CHECK constraint failed" in persist_errors[0].message
        assert report_path.exists()

    def test_a_rule_file_with_a_bad_dimension_degrades_the_run_to_partial(
        self, tmp_path: Path, make_sqlite_db
    ) -> None:
        """NEW-Q through the pipeline: refused at load, named in the report.

        Before the guard, this file loaded, the rule ran, and its findings
        were silently dropped at persistence while the run reported success —
        the founding failure mode of the repository. With the guard, the load
        fails, the rules stage is contained as a stage error naming the
        dimension, the run continues without those rules and reads
        ``partial``, and no out-of-set issue can exist to lose.
        """
        db_file = make_sqlite_db(
            "bad-dimension.db",
            """
            CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT);
            INSERT INTO customers VALUES (1, NULL);
            """,
        )
        bad_rules = tmp_path / "bad-dimension-rules.yaml"
        bad_rules.write_text(
            """
rules:
  - name: email_present
    dimension: accuracy
    severity: error
    scope: {table_pattern: "customers", column_pattern: "email"}
    expression: NOT NULL
    params: {}
""",
            encoding="utf-8",
        )

        result, report_path = self._pipeline(tmp_path, db_file, rule_files=[str(bad_rules)]).run()

        assert result.status == "partial"
        rule_errors = [e for e in result.stage_errors if e.stage == "apply_rules"]
        assert rule_errors, f"no apply_rules stage error: {result.stage_errors}"
        assert "accuracy" in rule_errors[0].message
        assert not [i for i in result.issues if i.dimension == "accuracy"]
        assert report_path.exists()
