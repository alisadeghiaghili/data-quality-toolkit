"""
dqt.common.models
=================

Core domain objects and configuration models for DQT.

Domain objects (dataclasses):
    PipelineResult, SchemaResult, TableResult, ColumnResult,
    DQMetric, DQIssue, Rule, RuleResult, RuleRunResult

Config models (Pydantic BaseModel):
    SamplingConfig, RuleScope, ConnectionConfig,
    DQPipelineConfig, RuleConfig

This module is intentionally pure data/domain: no DB connections,
no SQL, no I/O, no side effects.  It is the single source of truth
for DQT's type system, consumed by all other modules (pipeline,
storage, CLI, UI, bridges).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, get_args
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Literals (reused across domain objects)
# ---------------------------------------------------------------------------

RunStatus = Literal["success", "failed", "partial"]
IssueSeverity = Literal["info", "warning", "error", "critical"]
RuleStatus = Literal["pass", "fail", "error"]

# The closed set from docs/CONVENTIONS-DQT.md section 0.1. Adding a seventh
# value requires editing that section first; this alias is downstream of the
# document, not the other way round.
DQDimension = Literal[
    "completeness",
    "validity",
    "uniqueness",
    "consistency",
    "referential_integrity",
    "timeliness",
]


def get_args_of_dq_dimension() -> set[str]:
    """Return the closed set of data-quality dimension identifiers.

    Returns:
        Every value :data:`DQDimension` admits, as a set of strings.

    Example:
        assert "completeness" in get_args_of_dq_dimension()
    """
    return set(get_args(DQDimension))


# ===========================================================================
# SECTION 1 — Domain Objects (dataclasses)
# ===========================================================================


@dataclass
class StageError:
    """One pipeline stage that did not complete.

    Attributes:
        stage: Name of the stage, e.g. ``"discover_schema"``.
        message: What went wrong, in terms a DBA can act on.
        exception_type: Class name of the underlying exception, or
            ``"missing_input"`` where nothing was raised.

    Example:
        error = StageError(
            stage="discover_schema",
            message="unable to open database file",
            exception_type="OperationalError",
        )
    """

    stage: str
    message: str
    exception_type: str


@dataclass
class DQMetric:
    """A single data-quality metric measurement.

    A ``DQMetric`` captures a normalized score and optional raw value for one
    data-quality dimension at a specific scope (global, schema, table, or
    column) within a pipeline run.

    Attributes:
        run_id: Unique identifier of the pipeline run that produced this metric.
        dimension: The data-quality dimension being measured, e.g.
            ``"completeness"``, ``"validity"``, ``"uniqueness"``.
        score: Normalized quality score in the range [0.0, 1.0] where 1.0
            represents perfect quality.
        schema_name: Schema scope; ``None`` for global metrics.
        table_name: Table scope; ``None`` for schema- or global-level metrics.
        column_name: Column scope; ``None`` for table- or higher-level metrics.
        value: Raw measured value (e.g. null ratio = 0.07, distinct count = 42).
            ``None`` when no raw value is applicable.
        metadata: Arbitrary key/value pairs for context, such as thresholds
            applied or sample size used.

    Example::

        metric = DQMetric(
            run_id="run-001",
            dimension="completeness",
            score=0.93,
            table_name="customers",
            column_name="email",
            value=0.07,
            metadata={"threshold": 0.95, "sample_rows": 10000},
        )
    """

    run_id: str
    score: float
    dimension: DQDimension | None = None
    metric_name: str | None = None
    schema_name: str | None = None
    table_name: str | None = None
    column_name: str | None = None
    value: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Enforce the dimension/metric-name split.

        Raises:
            ValueError: If both or neither of ``dimension`` and
                ``metric_name`` are set, or if ``dimension`` is outside the
                closed set in ``docs/CONVENTIONS-DQT.md`` section 0.1.

        Example:
            DQMetric(run_id="r", score=1.0, metric_name="row_count")
        """
        if (self.dimension is None) == (self.metric_name is None):
            raise ValueError(
                "a DQMetric carries exactly one of dimension or metric_name: "
                "a quality judgement or a raw measurement, never both and never "
                f"neither. Got dimension={self.dimension!r}, "
                f"metric_name={self.metric_name!r}."
            )
        if self.dimension is not None and self.dimension not in get_args_of_dq_dimension():
            raise ValueError(
                f"dimension {self.dimension!r} is not one of the six in "
                f"CONVENTIONS-DQT.md section 0.1: "
                f"{sorted(get_args_of_dq_dimension())}. Adding a seventh means "
                "editing that section first."
            )


@dataclass
class DQIssue:
    """A single data-quality issue detected during a pipeline run.

    A ``DQIssue`` records one violation or anomaly found in the data, scoped
    to a specific schema/table/column.  It carries enough evidence for a DBA
    to diagnose and act on the problem.

    Attributes:
        issue_id: Unique identifier for this issue (e.g. a UUID).
        run_id: Identifier of the pipeline run that raised this issue.
        dimension: Data-quality dimension violated, typed as the closed
            :data:`DQDimension` set. The annotation is the compile-time
            guard; runtime enforcement lives at the two ends that lose
            data — :class:`RuleConfig` refuses an out-of-set dimension at
            construction (NEW-Q), and the storage ``CHECK`` raises at
            persistence instead of dropping the row (NEW-Y).
        severity: One of ``"info"``, ``"warning"``, ``"error"``, ``"critical"``.
        message: Human-readable description of the issue.
        evidence: Structured evidence supporting the issue, e.g.
            ``{"sample_values": ["", None, "N/A"], "null_count": 312}``.
        schema_name: Schema where the issue was found; ``None`` if global.
        table_name: Table where the issue was found; ``None`` if schema-level.
        column_name: Column where the issue was found; ``None`` if table-level.
        rule_name: Name of the rule that triggered this issue, or ``None`` if
            the issue was raised by a diagnostic (not a rule).

    Example::

        issue = DQIssue(
            issue_id="iss-0042",
            run_id="run-001",
            dimension="validity",
            severity="error",
            message="Column 'email' contains 312 values that are not valid e-mail addresses.",
            evidence={"invalid_count": 312, "sample": ["notanemail", "foo@"]},
            table_name="customers",
            column_name="email",
            rule_name="email_format_check",
        )
    """

    issue_id: str
    run_id: str
    dimension: DQDimension
    severity: IssueSeverity
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)
    schema_name: str | None = None
    table_name: str | None = None
    column_name: str | None = None
    rule_name: str | None = None


@dataclass
class ColumnResult:
    """Data-quality result for a single column.

    Aggregates all metrics and issues found for one column during a pipeline
    run, together with its database type and optional semantic classification.

    Attributes:
        schema_name: Name of the schema containing the column's table.
        table_name: Name of the table containing the column.
        column_name: Name of the column.
        db_type: Database-reported column type, e.g. ``"VARCHAR(255)"``,
            ``"INT"``, ``"TIMESTAMP"``.

            .. note::
                The design document names this field ``type``.  It is stored
                here as ``db_type`` to avoid shadowing the Python built-in
                ``type``.  All serialization layers MUST map ``db_type``
                back to ``"type"`` in external representations (JSON, reports).

        semantic_type: Optional semantic classification assigned by the
            classification module, e.g. ``"email"``, ``"phone"``, ``"iban"``,
            ``"national_id"``.  ``None`` if classification has not run or
            produced no result for this column.
        metrics: List of :class:`DQMetric` instances scoped to this column.
        issues: List of :class:`DQIssue` instances scoped to this column.
        patterns: The most common character-class format masks of the
            column's sampled text values (parity DQT-11), each
            ``{"pattern": mask, "count": n}``, or ``None`` when pattern
            mining was off or the column is not text. Carried from
            ``ColumnProfile.format_patterns``.

    Example::

        col = ColumnResult(
            schema_name="public",
            table_name="customers",
            column_name="email",
            db_type="VARCHAR(255)",
            semantic_type="email",
            metrics=[DQMetric(run_id="run-001", dimension="completeness", score=0.99)],
            issues=[],
        )
    """

    schema_name: str
    table_name: str
    column_name: str
    db_type: str
    semantic_type: str | None = None
    metrics: list[DQMetric] = field(default_factory=list)
    issues: list[DQIssue] = field(default_factory=list)
    patterns: list[dict[str, Any]] | None = None


@dataclass
class TableResult:
    """Data-quality result for a single database table.

    Aggregates column-level results, table-level metrics (e.g. row count,
    FK integrity), and table-scoped issues.

    Attributes:
        schema_name: Name of the schema containing this table.
        table_name: Name of the table.
        columns: Ordered list of :class:`ColumnResult` for every profiled
            column in this table.
        metrics: Table-level :class:`DQMetric` instances, e.g. row count,
            overall completeness score, FK violation count.
        issues: Table-scoped :class:`DQIssue` instances, e.g. duplicate
            primary-key rows, orphaned FK rows.

    Example::

        tbl = TableResult(
            schema_name="public",
            table_name="orders",
            columns=[],
            metrics=[DQMetric(run_id="run-001", dimension="uniqueness", score=1.0)],
            issues=[],
        )
    """

    schema_name: str
    table_name: str
    columns: list[ColumnResult] = field(default_factory=list)
    metrics: list[DQMetric] = field(default_factory=list)
    issues: list[DQIssue] = field(default_factory=list)


@dataclass
class SchemaResult:
    """Data-quality summary for a database schema.

    Holds references to all tables profiled within the schema and any
    schema-level metrics or issues (e.g. cross-table consistency checks).

    Attributes:
        schema_name: Name of the schema (e.g. ``"public"``, ``"dbo"``).
        tables: Names of all tables discovered and profiled within this schema.
        metrics: Schema-level :class:`DQMetric` instances.
        issues: Schema-level :class:`DQIssue` instances.

    Example::

        schema = SchemaResult(
            schema_name="public",
            tables=["customers", "orders", "products"],
            metrics=[],
            issues=[],
        )
    """

    schema_name: str
    tables: list[str] = field(default_factory=list)
    metrics: list[DQMetric] = field(default_factory=list)
    issues: list[DQIssue] = field(default_factory=list)


@dataclass
class RuleResult:
    """Outcome of evaluating one rule against one specific target.

    A ``RuleResult`` is produced per (rule, table) or per (rule, column)
    combination.  Use :class:`RuleRunResult` for the aggregated summary
    across all targets of a rule.

    Attributes:
        run_id: Pipeline run that evaluated this rule.
        rule_name: Name of the rule that was evaluated.
        status: ``"pass"`` if the rule passed, ``"fail"`` if it found
            violations, ``"error"`` if evaluation itself failed.
        schema_name: Schema of the evaluated target; ``None`` if not applicable.
        table_name: Table of the evaluated target; ``None`` if not applicable.
        column_name: Column of the evaluated target; ``None`` if table-level.
        details: Optional explanation of the result (e.g. count of failing
            rows, error message on ``"error"`` status).

    Example::

        result = RuleResult(
            run_id="run-001",
            rule_name="email_format_check",
            status="fail",
            table_name="customers",
            column_name="email",
            details="312 rows failed the regex pattern check.",
        )
    """

    run_id: str
    rule_name: str
    status: RuleStatus
    schema_name: str | None = None
    table_name: str | None = None
    column_name: str | None = None
    details: str | None = None


@dataclass
class RuleRunResult:
    """Aggregated summary of one rule's evaluation across all its targets.

    After evaluating a rule against all matching tables/columns, the pipeline
    produces one ``RuleRunResult`` summarizing how many targets passed, failed,
    or errored.

    Attributes:
        run_id: Pipeline run that evaluated this rule.
        rule_name: Name of the rule.
        targets_checked: Total number of table/column targets evaluated.
        targets_failed: Number of targets where the rule reported ``"fail"``.
        targets_error: Number of targets where evaluation itself failed.

    Example::

        summary = RuleRunResult(
            run_id="run-001",
            rule_name="not_null_email",
            targets_checked=3,
            targets_failed=1,
            targets_error=0,
        )
    """

    run_id: str
    rule_name: str
    targets_checked: int
    targets_failed: int
    targets_error: int


@dataclass
class ExcludedTable:
    """A table the pipeline deliberately skipped, with the reason it did.

    The pipeline filters discovered tables against the config's include/exclude
    rules.  Recording what was dropped -- and which rule dropped it -- turns a
    silent filter into an auditable one: a DBA can see that ``tmp_*`` caught
    these tables, rather than wondering whether it caught any at all.

    Attributes:
        schema_name: The excluded table's schema.
        table_name: The excluded table's name.
        reason: Human-readable why -- the include/exclude rule that dropped it.

    Example::

        # The pipeline records one of these per table its filters dropped;
        # the store round-trip test asserts exactly this shape:
        dropped = ExcludedTable(
            schema_name="main",
            table_name="tmp_log",
            reason="table 'tmp_log' matches exclude_tables",
        )
    """

    schema_name: str
    table_name: str
    reason: str


@dataclass
class PipelineResult:
    """Complete outcome of one DQT data-quality pipeline run.

    ``PipelineResult`` is the top-level container produced by
    :class:`dqt.pipeline.DQTPipeline`.  All downstream consumers — storage,
    reports, UI, and bridges — work from this single object.

    Attributes:
        run_id: Unique identifier for this run (e.g. a UUID or timestamp slug).
        connection_id: Identifier of the :class:`ConnectionConfig` used.
        started_at: UTC datetime when the run began.
        ended_at: UTC datetime when the run completed (success or failure).
        status: Overall run outcome: ``"success"``, ``"failed"``, or
            ``"partial"`` (some stages completed, some failed).
        schemas: One :class:`SchemaResult` per schema discovered and profiled.
        tables: All :class:`TableResult` objects keyed by
            ``"<schema_name>.<table_name>"``.
        excluded_tables: Tables the include/exclude filters dropped, each with
            the reason -- so a run records what it skipped, not only what it kept.
        metrics: Global cross-table metrics for this run.
        issues: Global list of all issues across every schema/table/column.
        rules_run: One :class:`RuleRunResult` per rule evaluated during the run.
        stage_errors: Stages that did not complete. Empty on a clean run;
            non-empty is what makes ``status`` other than ``"success"``
            explainable rather than merely reported.
        external_analyses: Results from optional external analyzers, keyed by
            tool name (e.g. ``{"missingly": {"public.customers": <report>}}``).
            DQT core never populates this; only bridge modules write here.

    Example::

        result = PipelineResult(
            run_id="run-20260703-001",
            connection_id="pg-prod",
            started_at=datetime(2026, 7, 3, 10, 0, 0),
            ended_at=datetime(2026, 7, 3, 10, 4, 23),
            status="success",
        )
    """

    run_id: str
    connection_id: str
    started_at: datetime
    ended_at: datetime
    status: RunStatus
    schemas: list[SchemaResult] = field(default_factory=list)
    tables: dict[str, TableResult] = field(default_factory=dict)
    metrics: list[DQMetric] = field(default_factory=list)
    issues: list[DQIssue] = field(default_factory=list)
    rules_run: list[RuleRunResult] = field(default_factory=list)
    dqt_version: str = ""
    external_analyses: dict[str, dict[str, Any]] = field(default_factory=dict)
    stage_errors: list[StageError] = field(default_factory=list)
    excluded_tables: list[ExcludedTable] = field(default_factory=list)


# ===========================================================================
# SECTION 2 — Domain Object: Rule (references RuleScope from config section)
# ===========================================================================


@dataclass
class Rule:
    r"""A declarative data-quality rule.

    A ``Rule`` defines a check to be evaluated against one or more
    table/column targets.  It is the domain shape this data model
    describes; the rules engine evaluates :class:`RuleConfig` directly —
    there is no conversion step between the two, and none is needed, so
    nothing here is on the engine's path.

    Attributes:
        name: Unique rule identifier (e.g. ``"not_null_email"``).
        dimension: Data-quality dimension this rule tests, e.g.
            ``"validity"``, ``"completeness"``, ``"uniqueness"``.
        severity: Default severity of issues raised when this rule fails.
            One of ``"info"``, ``"warning"``, ``"error"``, ``"critical"``.
        scope: A :class:`RuleScope` defining which tables/columns the rule
            applies to.
        expression: A DSL keyword from the closed set defining the check —
            ``NOT NULL``, ``UNIQUE``, ``RANGE``, ``REGEX``, ``REFERENCE``,
            ``UNIQUE_TOGETHER``, ``FOREIGN_KEY``, ``CONDITIONAL_NOT_NULL``,
            ``ROW_COUNT_MATCH``, ``AGGREGATE_MATCH``, ``FRESHNESS``,
            ``ROW_COUNT`` or ``SCHEMA_MATCH``.
            **Not a SQL fragment.** A fragment placed here is not executed; it
            produces an error-severity issue naming it as unknown. The closed
            set is what removes the SQL-injection surface from this field
            entirely, which is a stronger property than accepting free SQL
            would have been.
        params: Arbitrary additional parameters passed to the rule evaluator,
            e.g. ``{"pattern": "^[^@]+@[^@]+$", "min": 0}``.

    Example::

        rule = Rule(
            name="email_format_check",
            dimension="validity",
            severity="error",
            scope=RuleScope(table_pattern="customers", column_pattern="email"),
            expression="regex",
            params={"pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"},
        )
    """

    name: str
    dimension: str
    severity: IssueSeverity
    scope: RuleScope
    expression: str
    params: dict[str, Any] = field(default_factory=dict)


# ===========================================================================
# SECTION 3 — Config Models (Pydantic)
# ===========================================================================


class SamplingConfig(BaseModel):
    """How a caller asks profiling to read a sample instead of every row.

    Honoured by profiling since `1.1.0` (`NEW-Z`). **Rules never sample**,
    and that is deliberate rather than unfinished: a profile is a
    description, and "about 12% of ``email`` is NULL" is useful whether it
    came from every row or from fifty thousand. A rule is a *verdict*, and
    "``email`` has no duplicates" read off a sample means "none among the
    rows I looked at" -- a far more reassuring claim than the evidence
    supports.

    Every sampled profile records that it was sampled, so a reader never has
    to guess which kind of number they are looking at.

    .. note::

       ``seed`` is **refused** for a random sample rather than ignored. None
       of the three dialects can seed one inside a single scalar subquery:
       PostgreSQL needs a separate ``setseed()``, SQLite has no seedable
       ``RANDOM()``, and SQL Server's ``NEWID()`` takes none. A seed with
       ``first_n`` is accepted and harmless, because that sample is already
       reproducible.

    Attributes:
        strategy: ``"random"`` sorts before taking rows, which costs a sort
            but is representative; ``"first_n"`` stops early, which is cheap
            and biased toward whatever the table's physical order is.
            Defaults to ``"random"``.
        limit: Maximum rows to read. Must be a positive integer. A limit
            above the table's size reads the whole table, which is not an
            error. Defaults to ``10_000``.
        seed: Refused for a random sample, harmless for ``first_n``. See the
            note above.

    Example::

        cfg = SamplingConfig(strategy="random", limit=5000, seed=42)
    """

    # An unknown key is a mistake, not a suggestion. pydantic ignores extras by
    # default, which means "exclude_tabels" parses cleanly and DQT profiles
    # every table the author meant to skip. read_only is the reassuring case
    # rather than the representative one -- its default is already True, so
    # misspelling it fails safe; every other key fails in the direction of
    # doing more than was asked.
    model_config = ConfigDict(extra="forbid")

    strategy: Literal["random", "first_n"] = "random"
    limit: int = Field(default=10_000, gt=0, description="Maximum rows to sample.")
    seed: int | None = Field(default=None, description="Random seed for reproducibility.")


class ClassificationConfig(BaseModel):
    """Whether to infer each column's semantic type, and from how many rows.

    **This is the only stage that reads real values.** Everything else in DQT
    aggregates inside the database and brings back numbers; a checksum
    validator cannot work that way, because it has to see the value.

    That is why it is **off by default**, and the reason is what it reads
    rather than what it costs. The validators exist to recognise national
    IDs, IBANs and phone numbers -- so the stage is at its most useful
    exactly when the values are the ones least suitable for copying
    anywhere. Enabling it should be a decision someone made, not a default
    they inherited.

    When enabled it costs **one bounded query per table**: a single
    ``SELECT`` over every candidate column with a row limit, never one query
    per column and never an unbounded read.

    Attributes:
        enabled: Whether to classify at all. Defaults to ``False``.
        sample_size: Maximum rows to read per table. Defaults to ``1000``.
            Bounding this is what keeps the stage's memory flat regardless
            of table size.
        minimum_match_ratio: How much of a column must match a validator
            before DQT will call the column that type -- and therefore before
            it will call the remainder invalid. Defaults to ``0.8``. Below
            this the column is ``unknown``, and an unknown column has no
            expectation attached, so none of its values are called invalid.
        persian_normalization: Whether to fold Persian and Arabic digit and
            letter variants before matching. Defaults to ``False``. Useful
            where the same national ID is stored with Persian digits in one
            row and ASCII in the next.

    Example::

        cfg = ClassificationConfig(enabled=True, sample_size=500)
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    sample_size: int = Field(default=1000, gt=0, description="Maximum rows read per table.")
    minimum_match_ratio: float = Field(
        default=0.8, gt=0.0, le=1.0, description="Match share before a column is typed."
    )
    persian_normalization: bool = False


class TimelinessConfig(BaseModel):
    """When data counts as stale.

    DQT reports the age of a table's newest row without being told anything.
    It cannot say whether that age is a **problem**: forty days is alarming
    for an order ledger and unremarkable for an archive, and nothing in the
    data distinguishes them.

    So the age is always a measurement and becomes a judgement only here. A
    default would produce confident findings about tables DQT knows nothing
    about, which is the failure this project is organised against.

    Attributes:
        max_age_days: How old the newest row may be before the table is
            reported stale. Required -- there is no defensible default.

    Example::

        cfg = TimelinessConfig(max_age_days=7)
    """

    model_config = ConfigDict(extra="forbid")

    max_age_days: int = Field(gt=0, description="Maximum acceptable age of the newest row.")


class MissingnessConfig(BaseModel):
    """Whether to look at which columns go missing together.

    Profiling reports how much is missing per column. This reports what is
    missing *with* what, and they are different findings: three columns each
    20% NULL might be one broken upstream feed dropping all three from the
    same fifth of rows, or three unrelated gaps. The null counts are
    identical either way.

    **Off by default because it costs a second scan.** Profiling is already
    one deliberate full pass over the table, and doubling that should be a
    decision rather than a default someone inherits.

    This counts co-occurrence and asserts nothing about *why*. Inferring the
    mechanism -- whether the missingness is random -- is `missingly`'s job,
    reached through :mod:`dqt.bridges.missingly`, and DQT must not
    re-implement it.

    Attributes:
        enabled: Whether to compute the patterns. Defaults to ``False``.
        top_patterns: How many of the most common patterns to report.
            Defaults to ``5``. A table with twenty nullable columns admits a
            million possible patterns, so the query is bounded rather than
            read back in full.

    Example::

        cfg = MissingnessConfig(enabled=True, top_patterns=3)
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    top_patterns: int = Field(default=5, gt=0, description="Most common patterns to report.")


class MonitoringConfig(BaseModel):
    """When a metric moving counts as a problem.

    DQT records how far every metric moved since the last run without being
    told anything. It cannot say how far is **too** far: a completeness score
    that swings ten points a day is alarming on a customer table and normal
    on a staging table that is truncated and reloaded.

    So the change is always recorded on the metric and becomes an issue only
    here. This is the same split :class:`TimelinessConfig` makes, for the
    same reason.

    Only *drops* are reported. Getting better is not a problem, and a
    tolerance on the absolute change -- the obvious implementation -- would
    alert whenever the data got cleaner.

    Attributes:
        max_score_drop: How far a dimension score may fall between runs
            before the fall is reported. Required; there is no defensible
            default. A score is in ``[0, 1]``, so ``0.1`` is ten percentage
            points.

    Example::

        cfg = MonitoringConfig(max_score_drop=0.1)
    """

    model_config = ConfigDict(extra="forbid")

    max_score_drop: float = Field(
        gt=0.0, le=1.0, description="Permitted fall in a dimension score between runs."
    )


class AnomalyConfig(BaseModel):
    """When a metric moving past its *history* counts as an anomaly.

    :class:`MonitoringConfig` judges a run against the previous one -- two
    points. This judges the current run against the distribution of the last
    ``window_size`` stored runs for the same metric, which is what a DBA
    with months of history actually wants to know: is today's value out of
    family, not merely different from yesterday? Strategies and direction
    follow Deequ's ``MetricsRepository`` and Elementary's training-window
    anomaly detection; the statistics are 100% stdlib (:mod:`statistics`),
    because a dependency "just in case" is a repo rule.

    **The honesty rule is the load-bearing half.** Fewer than
    ``min_history_runs`` stored observations is *insufficient history*: zero
    anomalies are emitted and the count is recorded
    (``anomaly_insufficient_history_count``), never a verdict invented from
    two data points. ``weekday_seasonal`` applies the same rule to the runs
    of the current run's weekday alone.

    Attributes:
        strategy: Which statistic defines "out of family". Required -- the
            choice is a judgement, not a default. ``"z_score"`` (mean ±
            ``k`` × sample stdev), ``"mad"`` (median ± ``k`` × 1.4826 ×
            MAD, robust to a prior spike that would widen a z band),
            ``"ewma"`` (exponentially weighted moving average center),
            ``"relative_rate"`` (change relative to the previous run),
            ``"weekday_seasonal"`` (z-style band over the runs of the same
            weekday).
        k: The band multiplier for the spread strategies and the relative
            bound for ``"relative_rate"`` (a fraction: 0.5 means "more than
            a 50% relative change"). Note that a non-negative *fall* is
            bounded at 1.0 relative, so ``fall_only`` under the default
            ``k=3`` never fires on ``relative_rate`` -- lower ``k`` to
            detect volume drops, or use ``"both"``.
        tolerance: The smallest change worth reporting when the history has
            no spread (stdev or MAD of zero): any move past it flags, a
            zero move passes. ``0`` (the default) flags any move.
        alpha: The EWMA smoothing factor, in ``(0, 1]``. Only read by
            ``"ewma"``.
        window_size: How many prior runs form the baseline. Defaults to 14.
        min_history_runs: The silence threshold -- below it, no verdict. At
            least 2: a variance band needs two observations to exist.
        direction: ``"fall_only"`` (the default, for quality scores in
            ``[0, 1]`` so cleaner data never alerts), ``"rise_only"``, or
            ``"both"`` -- the last essential for row-count volume, where a
            10x duplicate load is a *rise*.

    Example::

        cfg = AnomalyConfig(strategy="z_score", min_history_runs=14)
    """

    model_config = ConfigDict(extra="forbid")

    strategy: Literal["z_score", "mad", "ewma", "relative_rate", "weekday_seasonal"]
    k: float = Field(default=3.0, gt=0.0)
    tolerance: float = Field(default=0.0, ge=0.0)
    alpha: float = Field(default=0.3, gt=0.0, le=1.0)
    window_size: int = Field(default=14, ge=2, le=3650)
    min_history_runs: int = Field(default=5, ge=2, le=3650)
    direction: Literal["fall_only", "rise_only", "both"] = "fall_only"


class ProfilingConfig(BaseModel):
    """Which column statistics to compute, and how exactly.

    Every statistic here rides in the **same single aggregate query** as the
    NULL counts, so none of them costs an extra scan. What they cost is work
    the server does during that one pass, and one of them costs
    substantially more than the others.

    ``COUNT(DISTINCT ...)`` has to hold every distinct value it has seen, so
    on a wide or high-cardinality table it is the one statistic that can cost
    real memory server-side. It is on by default anyway -- a profile without
    cardinality is not much of a profile, and profiling is already a
    deliberate full scan -- but it can be declined, and it can be estimated
    where the engine offers an estimator.

    Attributes:
        distinct_counts: Whether to count distinct values. Defaults to
            ``True``. When ``False``, ``ColumnProfile.distinct_count`` is
            ``None`` -- absent, which is distinct from the ``0`` an all-NULL
            column genuinely has.
        approximate_distinct: Whether to accept the dialect's estimating
            distinct count when it offers one. Defaults to ``False``. Only
            SQL Server does (``APPROX_COUNT_DISTINCT``); asking elsewhere is
            harmless and yields the exact count, and the profile then reports
            that it was exact.
        extract_patterns: Whether to mine character-class format masks from
            sampled text values (parity DQT-11). Defaults to ``False`` —
            unlike the statistics above, it does NOT ride the single
            aggregate query: it samples bounded values per text column and
            so adds statements, which is why it is off by default. On, each
            text column's profile carries its most common masks, the
            Persian-vs-ASCII digit split visible (``۹`` vs
            ``9``).
        discover_dependencies: Whether to discover unique column combinations
            and functional dependencies (parity DQT-12). Defaults to
            ``False`` -- like ``extract_patterns``, it does NOT ride the
            single aggregate query: it scans the table's column pairs, so it
            costs real queries when on. On, each ``TableProfile`` carries the
            discovered UCCs and dependencies, which ``dqt.suggest`` turns into
            ``UNIQUE_TOGETHER`` candidates.
        max_fd_columns: The column cap for dependency discovery (parity
            DQT-12). A table over the cap is refused by name -- the pair scan
            is quadratic in the column count. Defaults to 15.

    Example::

        cfg = ProfilingConfig(distinct_counts=True, approximate_distinct=False)
    """

    model_config = ConfigDict(extra="forbid")

    distinct_counts: bool = True
    approximate_distinct: bool = False
    extract_patterns: bool = False
    discover_dependencies: bool = False
    max_fd_columns: int = 15


class RuleScope(BaseModel):
    """Defines the target scope for a data-quality rule.

    A ``RuleScope`` specifies which schemas, tables, and columns a rule
    applies to, using exact names or glob-style patterns.  All fields are
    optional; omitting a field means "match all".

    Attributes:
        schema_pattern: Glob pattern for schema names, e.g. ``"public"``
            or ``"dbo_*"``.  ``None`` matches all schemas.
        table_pattern: Glob pattern for table names, e.g. ``"customer*"``.
            ``None`` matches all tables.
        column_pattern: Glob pattern for column names, e.g. ``"*_email"``.
            ``None`` matches all columns.

    Example::

        scope = RuleScope(table_pattern="customers", column_pattern="email")
    """

    # An unknown key is a mistake, not a suggestion. pydantic ignores extras by
    # default, which means "exclude_tabels" parses cleanly and DQT profiles
    # every table the author meant to skip. read_only is the reassuring case
    # rather than the representative one -- its default is already True, so
    # misspelling it fails safe; every other key fails in the direction of
    # doing more than was asked.
    model_config = ConfigDict(extra="forbid")

    schema_pattern: str | None = None
    table_pattern: str | None = None
    column_pattern: str | None = None


class ConnectionConfig(BaseModel):
    """Configuration for a database connection.

    ``ConnectionConfig`` is validated before any pipeline run.  Credentials
    MUST NOT appear in reports, logs, or UI artifacts.  DQT should operate
    with a read-only database role wherever possible.

    Attributes:
        id: Unique identifier for this connection (e.g. ``"pg-prod"``).
            Used to cross-reference runs.
        dsn: Database connection string.  May reference environment variables
            using ``${VAR_NAME}`` notation; expansion is handled by the
            connection layer, not this model.
        read_only: Whether DQT should enforce a read-only session.  Strongly
            recommended to be ``True`` in production.  Defaults to ``True``.
        ssl: Optional SSL/TLS parameters passed to the DB driver, e.g.
            ``{"sslmode": "require", "sslrootcert": "/path/to/ca.pem"}``.

    Example::

        conn = ConnectionConfig(
            id="pg-prod",
            dsn="${PROD_DB_DSN}",
            read_only=True,
            ssl={"sslmode": "require"},
        )
    """

    # An unknown key is a mistake, not a suggestion. pydantic ignores extras by
    # default, which means "exclude_tabels" parses cleanly and DQT profiles
    # every table the author meant to skip. read_only is the reassuring case
    # rather than the representative one -- its default is already True, so
    # misspelling it fails safe; every other key fails in the direction of
    # doing more than was asked.
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, description="Unique connection identifier.")
    dsn: str = Field(..., min_length=1, description="Database DSN; may use ${ENV_VAR} expansion.")
    read_only: bool = Field(default=True, description="Enforce read-only session.")
    ssl: dict[str, Any] | None = Field(default=None, description="SSL/TLS driver options.")

    @field_validator("dsn")
    @classmethod
    def dsn_must_not_be_empty(cls, v: str) -> str:
        """Reject blank or whitespace-only DSNs.

        A blank DSN fails later, inside a driver, with a message about the
        driver rather than about the config -- so it is refused here, where
        the field it came from can be named.

        Args:
            v: The DSN as written in the config.

        Returns:
            The DSN unchanged.

        Raises:
            ValueError: If the DSN is empty or only whitespace.

        Example:
            ConnectionConfig(id="c", dsn="sqlite:///dev.db")
        """
        if not v.strip():
            raise ValueError("dsn must not be blank; use a valid connection string or ${ENV_VAR}.")
        return v


class ActionConfig(BaseModel):
    """One outbound notification, fired for a run whose result matches.

    The exit code is the contract for CI; this is the contract for a human.
    A scheduled ``dqt profile`` that pages nobody on a broken run is a
    monitor that does not monitor. Each action names a webhook (Slack and
    Teams incoming webhooks both accept the plain JSON payload DQT sends)
    and a trigger condition evaluated from the run's two facts — its status
    and its issues' severities.

    The conditions form a widening ladder:

    - ``all`` — every run, clean or not.
    - ``on_failure`` — the run itself did not complete cleanly: status
      ``"failed"`` or ``"partial"``. Rule *findings* do not trip this rung;
      a run whose stages all completed is not a failed run, however dirty
      the data. Use the severity rungs for findings.
    - ``on_critical_failure`` — ``on_failure``, or any issue of severity
      ``"error"`` or ``"critical"``.
    - ``warning`` — ``on_critical_failure``, or any issue of severity
      ``"warning"``.

    Attributes:
        type: The delivery mechanism. Only ``"webhook"`` exists; the field
            is a discriminant so a future mechanism (email, a native
            Slack card) can arrive without renaming anything.
        name: Label for this action in logs and outcomes. Required: with
            two actions configured, "the alert failed" is not a message
            anybody can act on.
        url: The webhook endpoint. Must be ``http`` or ``https`` with a
            host. **Treat it as a credential** — Slack-style hooks embed a
            token in the path — DQT never logs it whole; errors carry a
            masked form (scheme, host, ``/***``).
        on: The trigger condition, from the ladder above. Defaults to
            ``"on_failure"``: the rung a DBA means when they say "page me
            if this breaks".
        timeout_seconds: Per-delivery HTTP timeout. Bounded because a
            webhook endpoint that has stopped answering must not hold a
            scheduled job hostage.
        cooldown_seconds: Suppress a second delivery of the *same* alert
            within this many seconds of the last successful one (parity
            DQT-13). A scheduled job is a fresh process each run, so the
            window is durable state in the run store's ``alert_state``, not
            memory: identical failures every fifteen minutes stop paging
            every fifteen minutes. ``0`` (the default) never suppresses --
            the pre-DQT-13 behavior. Bounded at seven days: a longer window
            is a different feature (a digest), not a cooldown. Needs a
            store to suppress against; without one every alert delivers.
        group_by_dimension: Split the run's issues by DQ dimension and fire
            one alert per dimension, each with its own cooldown identity
            (parity DQT-13). "Same alert" then means "same dimension on the
            same connection", so a validity problem and a completeness
            problem on one run are not each other's cooldown. Off by
            default: one alert per action per run, as before.

    Example::

        action = ActionConfig(
            name="slack-alerts",
            url="https://hooks.slack.com/services/T00/B00/XXXX",
            on="on_critical_failure",
        )
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["webhook"] = "webhook"
    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    on: Literal["all", "on_failure", "on_critical_failure", "warning"] = "on_failure"
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    cooldown_seconds: int = Field(default=0, ge=0, le=604800)
    group_by_dimension: bool = False

    @model_validator(mode="after")
    def url_must_be_http(self) -> ActionConfig:
        """Refuse anything that is not an http(s) URL with a host.

        Returns:
            The validated config.

        Raises:
            ValueError: If the scheme is not ``http``/``https``, or the URL
                names no host.

        Example:
            ActionConfig(name="x", url="https://example.com/hook")  # ok
        """
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(
                f"Action {self.name!r}: url must be an http(s) URL with a host, got {self.url!r}."
            )
        return self


class DQPipelineConfig(BaseModel):
    """Configuration for a DQT pipeline run.

    Defines which schemas/tables to include or exclude, optional sampling,
    metric thresholds, and rule file paths.  Validated by Pydantic before the
    pipeline starts.

    Attributes:
        connection_id: Must match the ``id`` of a :class:`ConnectionConfig`.
        include_schemas: If set, only these schema names are profiled.
        exclude_schemas: Schema names to skip.  Applied after ``include_schemas``.
        include_tables: If set, only these table names (unqualified) are profiled.
        exclude_tables: Table names to skip.
        sampling: Optional :class:`SamplingConfig` for large-table sampling.
        profiling: Optional :class:`ProfilingConfig` choosing which column
            statistics to compute.
        missingness: Optional :class:`MissingnessConfig` enabling
            co-occurrence patterns. Off unless given, because it costs a
            second scan.
        monitoring: Optional :class:`MonitoringConfig` saying how far a
            score may fall between runs. Without it drift is measured but
            not judged.
        anomaly: Optional :class:`AnomalyConfig` (added 2026-12-30, parity
            DQT-14) judging the current run against the *distribution* of
            the last ``window_size`` stored runs, not merely the previous
            one. ``None`` (the default) leaves it off: a config written
            before the key parses unchanged and behaves identically. When
            given, the run also records
            ``anomaly_insufficient_history_count`` -- the honesty rule's
            count of metrics too young for a verdict.
        timeliness: Optional :class:`TimelinessConfig` saying how old the
            newest row may be. Without it the age is measured but not judged.
        classification: Optional :class:`ClassificationConfig` enabling
            semantic typing. Off unless given, because it is the only stage
            that reads real values rather than aggregates.
        metric_thresholds: Minimum acceptable score per dimension, e.g.
            ``{"completeness": 0.95, "validity": 0.99}``.  Scores below
            threshold will raise issues.
        rule_files: Paths to YAML or JSON files containing rule definitions.
            Processed in order; later files can override earlier ones.
        actions: Outbound notifications to fire for this run's result. Empty
            by default — a config written before this key existed behaves
            identically. See :class:`ActionConfig` for the trigger ladder.
        only_if_changed: Skip the full run when the probe column has not
            moved since the previous run — the change gate behind
            ``--only-if-changed``.
        change_probe_column: The monotonic column the gate probes (e.g.
            ``id`` or ``created_at``); recorded on every run that has one.
        reference_connections: Named secondary connections (added
            2026-12-30, parity DQT-09) a reconciliation's ``reference_connection``
            param may name. DQT opens each one itself, read-only (enforced at
            load), to read the reference side of a cross-connection
            reconciliation; empty by default, so a config written before the
            key reconciles within one connection as before.

    Example::

        cfg = DQPipelineConfig(
            connection_id="pg-prod",
            include_schemas=["public"],
            exclude_tables=["audit_log"],
            metric_thresholds={"completeness": 0.95},
            rule_files=["rules/base.yaml", "rules/project_specific.yaml"],
        )
    """

    # An unknown key is a mistake, not a suggestion. pydantic ignores extras by
    # default, which means "exclude_tabels" parses cleanly and DQT profiles
    # every table the author meant to skip. read_only is the reassuring case
    # rather than the representative one -- its default is already True, so
    # misspelling it fails safe; every other key fails in the direction of
    # doing more than was asked.
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(..., min_length=1)
    include_schemas: list[str] | None = None
    exclude_schemas: list[str] | None = None
    include_tables: list[str] | None = None
    exclude_tables: list[str] | None = None
    sampling: SamplingConfig | None = None
    profiling: ProfilingConfig | None = None
    classification: ClassificationConfig | None = None
    timeliness: TimelinessConfig | None = None
    monitoring: MonitoringConfig | None = None
    # Added 2026-12-30 for the statistical anomaly engine (parity DQT-14).
    # Optional and None by default -- a config written before it parses
    # unchanged and runs identically, which is what makes it a minor rather
    # than a break. When present it judges each monitored series against its
    # stored history, and silence below min_history_runs is the rule, not a
    # fallback.
    anomaly: AnomalyConfig | None = None
    missingness: MissingnessConfig | None = None
    metric_thresholds: dict[str, float] | None = None
    rule_files: list[str] = Field(default_factory=list)
    actions: list[ActionConfig] = Field(default_factory=list)
    only_if_changed: bool = False
    change_probe_column: str | None = Field(default=None, min_length=1)
    # Added 2026-12-30 for cross-connection reconciliation (parity DQT-09).
    # Optional and empty by default -- a config written before it parses
    # unchanged, which is what makes it a minor rather than a break. Each
    # named secondary connection is opened by DQT for a reconciliation's
    # reference side, so it must be read-only (enforced below).
    reference_connections: dict[str, ConnectionConfig] = Field(default_factory=dict)

    @field_validator("reference_connections")
    @classmethod
    def reference_connections_must_be_read_only(
        cls, v: dict[str, ConnectionConfig]
    ) -> dict[str, ConnectionConfig]:
        """Refuse a writable secondary connection (parity DQT-09).

        DQT opens every ``reference_connections`` entry itself, to read the
        reference side of a reconciliation. A connection it opens must be
        read-only: a writable reference is a configuration mistake refused at
        load, not a surprise at run time. ``ConnectionConfig`` defaults to
        ``read_only=True``, so an entry that says nothing is safe; one that
        says ``read_only=False`` is refused by name.

        Args:
            v: The named secondary connections.

        Returns:
            The mapping unchanged.

        Raises:
            ValueError: If any entry is not read-only.

        Example:
            DQPipelineConfig(
                connection_id="pg",
                reference_connections={"wh": ConnectionConfig(id="wh", dsn="r.db")},
            )
        """
        for name, connection in v.items():
            if not connection.read_only:
                raise ValueError(
                    f"reference_connections[{name!r}] must be read_only=True: DQT "
                    "opens a secondary connection for reconciliation, and a writable "
                    "reference connection is a configuration mistake refused at load."
                )
        return v

    @model_validator(mode="after")
    def check_no_overlap_in_include_exclude(self) -> DQPipelineConfig:
        """Refuse a config that both includes and excludes the same name.

        Whichever way DQT resolved the contradiction, half the readers of the
        config would be surprised -- and a table silently skipped is the
        expensive half of that guess.

        Returns:
            The validated config.

        Raises:
            ValueError: If any schema or table name appears in both lists.

        Example:
            DQPipelineConfig(connection_id="c", include_tables=["orders"])
        """
        for attr in ("schemas", "tables"):
            inc: list[str] | None = getattr(self, f"include_{attr}")
            exc: list[str] | None = getattr(self, f"exclude_{attr}")
            if inc and exc:
                overlap = set(inc) & set(exc)
                if overlap:
                    raise ValueError(
                        f"The same {attr} name(s) appear in both "
                        f"include_{attr} and exclude_{attr}: {sorted(overlap)}."
                    )
        return self

    @field_validator("metric_thresholds")
    @classmethod
    def thresholds_must_be_in_range(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        """Refuse thresholds outside the range scores can take.

        Metric scores are normalised to ``[0, 1]``, so a threshold of ``95``
        can never be met and one of ``-1`` can never be missed. Both are
        almost always a percentage written where a fraction was meant.

        Args:
            v: The threshold mapping, or None when none was given.

        Returns:
            The mapping unchanged, or None.

        Raises:
            ValueError: If any threshold falls outside ``[0.0, 1.0]``.

        Example:
            DQPipelineConfig(connection_id="c", metric_thresholds={"completeness": 0.95})
        """
        if v is None:
            return v
        out_of_range = {k: val for k, val in v.items() if not (0.0 <= val <= 1.0)}
        if out_of_range:
            raise ValueError(
                f"metric_thresholds values must be in [0.0, 1.0]. "
                f"Out-of-range entries: {out_of_range}."
            )
        return v

    @model_validator(mode="after")
    def gate_needs_a_probe(self) -> DQPipelineConfig:
        """Refuse a change gate with nothing to probe.

        ``only_if_changed`` compares a column against the previous run's
        value; without the column there is nothing to compare, and a gate
        that compares nothing would skip every run or none of them. The
        half-request fails loudly at config time instead.

        Returns:
            The validated config.

        Raises:
            ValueError: If ``only_if_changed`` is set without
                ``change_probe_column``.

        Example:
            DQPipelineConfig(
                connection_id="c", only_if_changed=True, change_probe_column="id"
            )
        """
        if self.only_if_changed and not self.change_probe_column:
            raise ValueError(
                "only_if_changed requires change_probe_column: the gate "
                "compares that column against the previous run's value."
            )
        return self


#: The operators a row filter may use — a closed set for the same reason
#: the expressions are one: a rule file is trusted input, and "trusted"
#: still does not mean "arbitrary SQL". ``LIKE`` and friends would hand a
#: config file the pattern-matching escape hatch the expression set exists
#: to refuse.
RuleFilterOp = Literal[
    "equals",
    "not_equals",
    "is_null",
    "is_not_null",
    "greater_than",
    "greater_or_equal",
    "less_than",
    "less_or_equal",
]


class RuleFilter(BaseModel):
    """The row subset a rule evaluates over (added 2026-12-14, parity Phase 1.5b).

    ``status = 'active'`` as data, not as SQL: a column, one operator from
    the closed set, and a bound value. The rules engine runs the rule's
    aggregates inside a filtered derived table built from it, so the rule
    sees only the rows it names — "check NOT NULL on email, but only for
    active customers".

    Attributes:
        column: The column the predicate tests.
        op: One of :data:`RuleFilterOp`.
        value: The value compared against — required for every operator
            except ``is_null`` / ``is_not_null``, which take none. The
            value is bound, never interpolated; the column's own affinity
            governs the comparison, the same rules that govern every other
            bound in the engine.

    Example:
        filter = RuleFilter(column="status", op="equals", value="active")
        assert filter.op == "equals"
    """

    model_config = ConfigDict(extra="forbid")

    column: str = Field(..., min_length=1, description="Column the predicate tests.")
    op: RuleFilterOp
    value: Any = None

    @model_validator(mode="after")
    def the_value_must_match_the_operator(self) -> RuleFilter:
        """Refuse a filter that says two things at once, or neither.

        ``is_null`` with a value states two different predicates; a value
        operator without one compares against nothing. Both are refused at
        config-load time, where the author can see them, rather than at
        evaluation time, where they would surface as an error issue among
        data findings.

        Returns:
            The validated filter.

        Raises:
            ValueError: On a mismatch between operator and value.

        Example:
            with pytest.raises(ValidationError):
                RuleFilter(column="s", op="is_null", value="x")
        """
        needs_value = self.op not in ("is_null", "is_not_null")
        if needs_value and self.value is None:
            raise ValueError(
                f"a filter with op {self.op!r} requires a value: comparing a "
                "column against nothing is never what the author meant"
            )
        if not needs_value and self.value is not None:
            raise ValueError(
                f"a filter with op {self.op!r} takes no value: "
                f"{self.value!r} says two different predicates at once"
            )
        return self


class RuleThresholds(BaseModel):
    """Verdict thresholds for a count-based rule: warn, fail, critical.

    Added 2026-12-14 for competitive parity Phase 1.5a, and given its
    third rung 2026-12-30 for parity DQT-03: a rule with thresholds does
    not fire on its first violation. It compares its own violation count
    against a ladder — reaching the critical bound produces an issue at
    ``"critical"`` severity, reaching the fail bound one at the rule's own
    severity, reaching only the warn bound one at ``"warning"``, and
    reaching no bound produces nothing. Zero violations always pass
    whatever the bounds say, and bounds are inclusive. The rungs ascend:
    warn <= fail <= critical wherever the kinds agree, and the model
    refuses an inverted ladder.

    Bounds come in two kinds: ``*_at`` are counts; ``*_percent_at`` are
    percentages of the population the check evaluates. The engine refuses
    percent bounds for the table-level expressions (their aggregates do not
    compute a row count) and refuses the whole key for expressions that
    produce no violation count — each of those has its own knob. A
    two-tier ladder behaves exactly as it did before the third rung
    existed.

    Attributes:
        warn_at: Violation count at which the warn tier is reached.
        fail_at: Violation count at which the fail tier is reached.
        critical_at: Violation count at which the critical tier is reached.
        warn_percent_at: Percentage at which the warn tier is reached.
        fail_percent_at: Percentage at which the fail tier is reached.
        critical_percent_at: Percentage at which the critical tier is
            reached.

    Example:
        thresholds = RuleThresholds(warn_at=1, fail_at=10, critical_at=50)
        assert thresholds.critical_at == 50
    """

    model_config = ConfigDict(extra="forbid")

    warn_at: float | None = None
    fail_at: float | None = None
    critical_at: float | None = None
    warn_percent_at: float | None = None
    fail_percent_at: float | None = None
    critical_percent_at: float | None = None

    @field_validator(
        "warn_at",
        "fail_at",
        "critical_at",
        "warn_percent_at",
        "fail_percent_at",
        "critical_percent_at",
        mode="before",
    )
    @classmethod
    def a_bound_is_a_number_not_a_boolean(cls, v: Any) -> Any:
        """Refuse booleans before pydantic could coerce them.

        ``True`` is not a quantity — the same refusal the params validator
        makes for RANGE bounds, for the same reason.

        Args:
            v: The raw bound as written in the config.

        Returns:
            The value unchanged when it is not a boolean.

        Raises:
            ValueError: If the value is a boolean.

        Example:
            RuleThresholds(warn_at=True)  # raises
        """
        if isinstance(v, bool):
            raise ValueError(
                "a threshold bound must be a number, not a boolean: True is not a quantity"
            )
        return v

    @model_validator(mode="after")
    def the_ladder_must_be_coherent(self) -> RuleThresholds:
        """Refuse ladders that are empty, ambiguous, or inverted.

        An empty ladder would mean "never fire", and that is what
        ``enabled: false`` is for — a thresholds block that silently means
        it is the silent-drop pattern this repo refuses. Two bounds on one
        tier are ambiguous. An inverted same-kind ladder can never fire its
        fail tier. Cross-kind inversion (a count fail bound below a percent
        warn bound) depends on the row count, which the model cannot see —
        the engine resolves it at runtime with fail taking precedence.

        Returns:
            The validated model.

        Raises:
            ValueError: On any of the shapes above.

        Example:
            with pytest.raises(ValidationError):
                RuleThresholds()
        """
        bounds = {
            "warn_at": self.warn_at,
            "fail_at": self.fail_at,
            "critical_at": self.critical_at,
            "warn_percent_at": self.warn_percent_at,
            "fail_percent_at": self.fail_percent_at,
            "critical_percent_at": self.critical_percent_at,
        }
        if all(value is None for value in bounds.values()):
            raise ValueError(
                "A thresholds block needs at least one bound: warn_at, fail_at, "
                "critical_at, warn_percent_at, fail_percent_at or "
                "critical_percent_at. An empty ladder would mean 'never fire', "
                "and that is what enabled: false is for."
            )
        for name, value in bounds.items():
            if value is not None and value < 0:
                raise ValueError(f"thresholds.{name} cannot be negative (got {value}).")
        if self.warn_at is not None and self.warn_percent_at is not None:
            raise ValueError(
                "The warn tier takes exactly one bound: warn_at (a count) or "
                "warn_percent_at (a percent), not both."
            )
        if self.fail_at is not None and self.fail_percent_at is not None:
            raise ValueError(
                "The fail tier takes exactly one bound: fail_at (a count) or "
                "fail_percent_at (a percent), not both."
            )
        if self.warn_at is not None and self.fail_at is not None and self.fail_at < self.warn_at:
            raise ValueError(
                f"The fail bound ({self.fail_at}) is below the warn bound "
                f"({self.warn_at}): the ladder is inverted."
            )
        if (
            self.critical_at is not None
            and self.fail_at is not None
            and self.critical_at < self.fail_at
        ):
            raise ValueError(
                f"The critical bound ({self.critical_at}) is below the fail "
                f"bound ({self.fail_at}): the ladder is inverted."
            )
        if (
            self.critical_at is not None
            and self.warn_at is not None
            and self.critical_at < self.warn_at
        ):
            raise ValueError(
                f"The critical bound ({self.critical_at}) is below the warn "
                f"bound ({self.warn_at}): the ladder is inverted."
            )
        if (
            self.warn_percent_at is not None
            and self.fail_percent_at is not None
            and self.fail_percent_at < self.warn_percent_at
        ):
            raise ValueError(
                f"The fail percent bound ({self.fail_percent_at}) is below the "
                f"warn percent bound ({self.warn_percent_at}): the ladder is inverted."
            )
        if (
            self.critical_percent_at is not None
            and self.fail_percent_at is not None
            and self.critical_percent_at < self.fail_percent_at
        ):
            raise ValueError(
                f"The critical percent bound ({self.critical_percent_at}) is "
                f"below the fail percent bound ({self.fail_percent_at}): the "
                "ladder is inverted."
            )
        if (
            self.critical_percent_at is not None
            and self.warn_percent_at is not None
            and self.critical_percent_at < self.warn_percent_at
        ):
            raise ValueError(
                f"The critical percent bound ({self.critical_percent_at}) is "
                f"below the warn percent bound ({self.warn_percent_at}): the "
                "ladder is inverted."
            )
        return self


class RuleConfig(BaseModel):
    """Declarative configuration for a single data-quality rule.

    ``RuleConfig`` is the serializable form of a :class:`Rule` as it appears
    in YAML/JSON rule files.  The rules engine converts ``RuleConfig``
    instances into ``Rule`` domain objects before evaluation.

    Attributes:
        name: Unique rule name.  Must be a non-empty slug (no spaces).
        dimension: Data-quality dimension this rule tests.  Must be one of
            the six closed-set values; anything else is refused at
            construction (BACKLOG NEW-Q), because the store's CHECK
            constraint would refuse its findings at persistence.
        severity: Default issue severity when this rule fails.
        scope: :class:`RuleScope` specifying target schemas/tables/columns.
        expression: A DSL keyword from the closed set the rules engine
            dispatches over. Not a SQL fragment: an unknown value produces an
            error-severity issue rather than being executed.
        params: Additional parameters forwarded to the rule evaluator.
        thresholds: Optional :class:`RuleThresholds` ladder (added
            2026-12-14, parity Phase 1.5a). Without it the rule fires on its
            first violation at ``severity``; with it, the violation count is
            tiered and the warn tier reports at ``"warning"`` regardless.
            Applies to the count-based expressions only; the engine refuses
            it elsewhere, by name.
        filter: Optional :class:`RuleFilter` row subset (added 2026-12-14,
            parity Phase 1.5b). The rule's aggregates run inside a filtered
            derived table, so the rule sees only the rows it names; percent
            thresholds are of that subset. v1: the four column-level
            count-based expressions (NOT NULL, UNIQUE, RANGE, REGEX); the
            engine refuses it elsewhere, by name.
        group_by: Optional segmentation columns (added 2026-12-30, parity
            DQT-08). A non-empty tuple turns the rule into a *segmented*
            check: the expression's violation count is evaluated per group in
            one ``GROUP BY`` pass, and the finding reports the total number of
            failing groups plus the worst ``MAX_GROUP_EVIDENCE`` groups in its
            evidence — never one query per group. At most four columns; only
            the count-based expressions accept it, and the engine refuses it
            elsewhere, by name.
        enabled: ``False`` skips the rule before any compile (added
            2026-12-14). The run summary still names it, with zero targets —
            a disabled rule is a decision the rule file recorded, and the
            report is where that decision stays visible.

    Example::

        cfg = RuleConfig(
            name="not_null_order_id",
            dimension="completeness",
            severity="critical",
            scope=RuleScope(table_pattern="orders", column_pattern="order_id"),
            expression="NOT NULL",
            params={},
        )
    """

    # An unknown key is a mistake, not a suggestion. pydantic ignores extras by
    # default, which means "exclude_tabels" parses cleanly and DQT profiles
    # every table the author meant to skip. read_only is the reassuring case
    # rather than the representative one -- its default is already True, so
    # misspelling it fails safe; every other key fails in the direction of
    # doing more than was asked.
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, description="Unique rule identifier.")
    dimension: str = Field(..., min_length=1)
    severity: IssueSeverity
    scope: RuleScope
    expression: str = Field(..., min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    thresholds: RuleThresholds | None = None
    enabled: bool = True
    filter: RuleFilter | None = None
    group_by: tuple[str, ...] = Field(
        default=(),
        description="Segmentation columns for a segmented (group_by) check.",
    )

    @field_validator("name")
    @classmethod
    def name_must_be_slug(cls, v: str) -> str:
        """Refuse rule names containing spaces.

        A rule name is an identifier: it appears in issue records, in the
        rules screen's URLs, and in CLI output. A space survives none of
        those cleanly.

        Args:
            v: The rule name as written in the config.

        Returns:
            The name unchanged.

        Raises:
            ValueError: If the name contains a space.

        Example:
            RuleConfig(name="not-null-email", ...)
        """
        if " " in v:
            raise ValueError(
                f"Rule name '{v}' must not contain spaces. Use underscores or hyphens instead."
            )
        return v

    @field_validator("dimension")
    @classmethod
    def dimension_must_be_in_the_closed_set(cls, v: str) -> str:
        """Refuse a rule dimension outside the six-value closed set (NEW-Q).

        The store's CHECK constraint refuses out-of-set dimensions at
        persistence. Before this guard, a rule carrying one — the stale
        ``accuracy`` spelling was the found case — ran normally and its
        findings were then silently dropped: the run reported success and
        the findings were gone. Refusing at construction is the earliest
        point that sees the rule, before any query runs and before any
        issue exists; an error issue stamped with an out-of-set dimension
        would itself be refused by the store.

        Membership is exact, matching the storage CHECK and the
        :data:`DQDimension` literal: a guard more lenient than the store
        would only move the failure from load time to persistence time.

        Args:
            v: The rule dimension as written in the config.

        Returns:
            The dimension unchanged.

        Raises:
            ValueError: If *v* is not one of the six closed-set values.

        Example:
            RuleConfig(name="not-null-email", dimension="completeness", ...)
        """
        if v not in get_args_of_dq_dimension():
            allowed = ", ".join(sorted(get_args_of_dq_dimension()))
            raise ValueError(
                f"Rule dimension '{v}' is not one of the six in the closed set "
                f"({allowed}). The store refuses out-of-set dimensions at "
                "persistence, so a rule carrying one would run and then lose "
                "its findings (BACKLOG NEW-Q). Spelling is exact — see "
                "docs/CONVENTIONS-DQT.md section 0.1."
            )
        return v

    @field_validator("params")
    @classmethod
    def range_bounds_must_be_numeric(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Reject non-numeric ``params.min`` / ``params.max`` values.

        The ``range`` rule expression (:mod:`dqt.sql.rules`) binds these
        values as DBAPI query parameters. Rejecting a non-numeric value here,
        before the config ever reaches the query builder, is defense in
        depth alongside parameterization: a string payload cannot reach the
        SQL layer through this field even if a call site were to bind it
        incorrectly.

        Args:
            v: The rule's params mapping.

        Returns:
            The mapping unchanged.

        Raises:
            ValueError: If ``params.min`` or ``params.max`` is present and
                is not a number.

        Example:
            RuleConfig(name="age", expression="RANGE", params={"min": 0, "max": 120}, ...)
        """
        for key in ("min", "max"):
            if key not in v:
                continue
            bound = v[key]
            if isinstance(bound, bool) or not isinstance(bound, int | float):
                raise ValueError(
                    f"RuleConfig.params[{key!r}] must be an int or float, "
                    f"got {type(bound).__name__}."
                )
        return v

    @field_validator("group_by")
    @classmethod
    def group_by_must_be_a_bounded_column_tuple(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        """Refuse an unbounded or empty ``group_by`` (parity DQT-08).

        Segmentation is a lens on the rows, not a free-for-all: at most four
        columns (a five-column ``GROUP BY`` is a different query per rule, and
        a mistake more often than a design), and every column a non-empty
        string (an empty column name cannot be quoted into a ``GROUP BY``).
        Whether each column exists on the target table is checked at compile
        time, where the table is known.

        Args:
            v: The group_by tuple as written in the config.

        Returns:
            The tuple unchanged.

        Raises:
            ValueError: If more than four columns, or an empty/blank column.

        Example:
            RuleConfig(name="r", ..., group_by=("branch_id", "country"))
        """
        if len(v) > 4:
            raise ValueError(
                f"group_by takes at most 4 columns (got {len(v)}): a wider "
                "GROUP BY is a different query per rule, not a segmentation."
            )
        for column in v:
            if not column.strip():
                raise ValueError(f"group_by columns must be non-empty strings (got {column!r}).")
        return v


# ---------------------------------------------------------------------------
# Public re-exports  (consumed by dqt/__init__.py)
# ---------------------------------------------------------------------------

__all__ = [
    # Literals
    "RunStatus",
    "IssueSeverity",
    "RuleStatus",
    "DQDimension",
    # Domain objects
    "DQMetric",
    "DQIssue",
    "StageError",
    "ClassificationConfig",
    "ColumnResult",
    "TableResult",
    "TimelinessConfig",
    "SchemaResult",
    "Rule",
    "RuleResult",
    "RuleRunResult",
    "MissingnessConfig",
    "MonitoringConfig",
    "PipelineResult",
    "ProfilingConfig",
    "CleansingConfig",
    "CleansingPlan",
    "CleansingLog",
    "CleansingResult",
    # Config models
    "SamplingConfig",
    "RuleScope",
    "ConnectionConfig",
    "DQPipelineConfig",
    "RuleConfig",
]


# ---------------------------------------------------------------------------
# Cleansing
# ---------------------------------------------------------------------------
#
# These are domain types rather than SQL machinery: a config is what was
# asked for, a plan is what a reviewer approved, a log entry is what was
# done, and a result is what came back. None of them knows a dialect.
#
# `ARC-01` is what moved them here. RunStore has to reconstruct a stored plan,
# and reaching into dqt.sql.cleansing to do it made persistence depend on an
# adapter -- an outward dependency, written as a deferred import so a
# module-scope reading of the file did not show it. dqt.sql.cleansing
# re-exports all four, so nothing a caller imports has moved.


@dataclass
class CleansingConfig:
    """Declarative configuration for one cleansing operation.

    A :class:`CleansingConfig` describes a single cleansing step to apply to
    a specific table (and optionally column).  Multiple configs are combined
    into a list and passed to :func:`apply_cleansing`.

    Attributes:
        table_name: Target table name.
        column_name: Target column name, or ``None`` for table-level operations
            (e.g. deduplication).
        operation: One of ``"standardize"``, ``"deduplicate"``,
            ``"lookup_correct"``, ``"quarantine"`` (added 2026-12-14,
            parity Phase 1.7a: move rule-invalid rows to a DBA-owned
            destination table with evidence, reversibly).
        params: Operation-specific parameters (see each operation's docstring).
        schema_name: Optional schema qualifier.  Defaults to ``None``.
        enabled: Set to ``False`` to skip this config without removing it.

    Example::

        cfg = CleansingConfig(
            table_name="users",
            column_name="email",
            operation="standardize",
            params={"case": "lower", "trim": True},
        )
    """

    table_name: str
    column_name: str | None
    operation: Literal["standardize", "deduplicate", "lookup_correct", "quarantine"]
    params: dict[str, Any] = field(default_factory=dict)
    schema_name: str | None = None
    enabled: bool = True


@dataclass
class CleansingLog:
    """Audit record for a single value change produced by a cleansing operation.

    A :class:`CleansingLog` entry is created for every row affected by a
    cleansing step.  The log contains enough information to reproduce or undo
    the change manually.

    Attributes:
        run_id: Pipeline run identifier.
        operation: Cleansing operation that produced this entry.
        schema_name: Schema of the affected table (may be ``None``).
        table_name: Table where the change occurred.
        column_name: Column where the change occurred (``None`` for
            row-level operations such as deduplication).
        row_key: Dict representing the identifying column(s) and their values
            for the affected row (e.g. ``{"id": 42}``).
        before_value: Value before the change (``None`` for deleted rows).
        after_value: Value after the change (``None`` for deleted rows).

    Example::

        entry = CleansingLog(
            run_id="run-001",
            operation="standardize",
            table_name="users",
            column_name="email",
            row_key={"id": 7},
            before_value="  Alice@Example.COM  ",
            after_value="alice@example.com",
        )
    """

    run_id: str
    operation: str
    table_name: str
    schema_name: str | None = None
    column_name: str | None = None
    row_key: dict[str, Any] = field(default_factory=dict)
    before_value: Any = None
    after_value: Any = None


@dataclass
class CleansingResult:
    """Summary of all changes applied during one cleansing run.

    Attributes:
        run_id: Pipeline run identifier.
        log: Ordered list of all :class:`CleansingLog` entries produced
            during this run. When ``dry_run`` is ``True``, these entries
            describe changes that *would* be made — the database was not
            touched.
        total_changes: Total number of value-level changes (UPDATE + DELETE).
            When ``dry_run`` is ``True``, this counts planned changes, not
            changes actually applied.
        tables_affected: Number of distinct tables that were modified (or,
            in dry-run mode, that would have been modified).
        errors: List of error messages for operations that could not be
            applied (non-fatal; the run continues).
        dry_run: ``True`` if this result came from a preview run that
            executed no mutating SQL and committed nothing (the default for
            :func:`apply_cleansing`); ``False`` if the changes described by
            ``log`` were actually written and committed.

    Example::

        result = apply_cleansing(run_id="run-001", ..., dry_run=False)
        print(result.total_changes, result.tables_affected)
    """

    run_id: str
    log: list[CleansingLog] = field(default_factory=list)
    total_changes: int = 0
    tables_affected: int = 0
    errors: list[str] = field(default_factory=list)
    dry_run: bool = True


@dataclass
class CleansingPlan:
    """What a cleansing run would change, computed and stored before it runs.

    A plan is the addressable unit `Q2` chose over a discarded ``--dry-run``
    preview: what a reviewer approved and what is later executed are the same
    object, retrieved by ``plan_id`` rather than reconstructed.

    Attributes:
        plan_id: Identifier assigned at planning time.
        connection_id: Connection the plan was computed against.
        configs: The cleansing configs it covers.
        created_at: When planning ran.
        changes: One entry per row that would change, with its before-value.
        fingerprint: Digest of the affected rows as they were at planning
            time, used to refuse a stale plan.
        run_id: Pipeline run that produced it, or None for an ad hoc call.
        applied_at: When it was executed, or None if it has not been.

    Example:
        plan = cleanse_plan(connection_config, configs, store=store)
    """

    plan_id: str
    connection_id: str
    configs: list[CleansingConfig]
    created_at: datetime
    changes: list[CleansingLog] = field(default_factory=list)
    fingerprint: str = ""
    run_id: str | None = None
    applied_at: datetime | None = None
