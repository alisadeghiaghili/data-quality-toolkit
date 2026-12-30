# DQT — Data Model and Storage (CONVENTIONS-DQT-data-model)

> Normative for class shapes, the aggregation contract, and the storage schema.
> Ranked below `docs/CONVENTIONS-DQT.md` — see `00-START-HERE.md` §1. Where this
> document and the code disagree, the code wins and this document is the bug.

**Verified against source:** 2026-12-13 at commit `c08feb4`.

---

## 0. Two model families — do not mix them up

`common/models.py` contains **two kinds of class with two different base
mechanisms**, and confusing them is the most common mistake made against this
file.

| Family | Mechanism | Classes | Validation |
|---|---|---|---|
| **Result models** | plain `@dataclass` | `StageError`, `DQMetric`, `DQIssue`, `ColumnResult`, `TableResult`, `SchemaResult`, `RuleResult`, `RuleRunResult`, `PipelineResult`, `Rule`, `CleansingConfig`, `CleansingLog`, `CleansingResult`, `CleansingPlan` | Type hints only — except `DQMetric`, whose `__post_init__` enforces the `dimension`/`metric_name` split and the closed `DQDimension` set. |
| **Config models** | Pydantic v2 `BaseModel` | `SamplingConfig`, `ClassificationConfig`, `TimelinessConfig`, `MissingnessConfig`, `MonitoringConfig`, `ProfilingConfig`, `RuleScope`, `RuleThresholds`, `RuleFilter`, `ConnectionConfig`, `DQPipelineConfig`, `RuleConfig` | Full Pydantic validation, plus `field_validator` / `model_validator`. Every one sets `extra="forbid"`. |

Consequences you must design around:

- **Result models accept anything the type checker lets through — with one
  exception.** `DQMetric.__post_init__` raises `ValueError` when both or neither
  of `dimension` / `metric_name` is set, or when `dimension` is outside the
  closed six-value set. Everywhere else runtime validation is absent: a
  `DQIssue` with `dimension="banana"`, or a `DQMetric` with `score=17.4`,
  constructs cleanly. Only `mypy --strict` catches shape errors, and it cannot
  catch value errors. Where a result value must be constrained, the constraint
  belongs either in the emitting code or in a storage `CHECK` — not in a
  docstring. (`DQIssue.dimension` is annotated `DQDimension` as of
  2026-12-15, so mypy catches it at compile time — at runtime it is still
  the storage CHECK that refuses it, loudly, with a rollback; `DQMetric`'s
  dimension is the only one also closed at runtime.)
- **Config models validate at load.** Anything read from YAML/JSON goes through
  Pydantic and fails loudly on bad input. This is the correct boundary and should
  stay.
- Do not "helpfully" convert the result dataclasses to `BaseModel` without a
  reason. They are hot-path objects constructed per column per run; the current
  split is a defensible performance decision. If you change it, change it
  deliberately and say why here.

Type aliases (`Literal`, exported):

```python
RunStatus     = Literal["success", "failed", "partial"]
IssueSeverity = Literal["info", "warning", "error", "critical"]
RuleStatus    = Literal["pass", "fail", "error"]
DQDimension   = Literal["completeness", "validity", "uniqueness",
                        "consistency", "referential_integrity", "timeliness"]
```

`DQDimension` exists and is the closed six-value set from
`CONVENTIONS-DQT.md` §0.1; it is exported from the `dqt` package root and
enforced at runtime by `DQMetric.__post_init__` and in the storage DDL by
`CHECK`s (§4.2–§4.3). `BACKLOG.md` `NEW-A` is fixed. Adding a seventh value
means editing `CONVENTIONS-DQT.md` §0.1 first — the alias is downstream of the
document, not the other way round.

---

## 1. The aggregation contract

**`PipelineResult.issues` and `PipelineResult.metrics` are the only canonical,
flat, complete lists.** Everything else is a view.

`PipelineResult.schemas[*].issues`, `.tables[*].issues`,
`.tables[*].columns[*].issues` and their `.metrics` counterparts are
**non-authoritative navigational views**. They exist so a report can render a
tree without re-filtering the global list.

Therefore:

- To count issues, count `PipelineResult.issues`. Once.
- **Never sum the nested lists.** An issue scoped to a column may legitimately
  appear in the column view, the table view, and the global list. Summing them
  produces a number that is confidently, silently wrong — and it will look
  plausible, which is worse.
- Persistence reads the flat lists only. `RunStore.save_run` must never walk the
  tree.
- Any UI or report total must state which list it counted.

---

## 2. Result models

### 2.1 `PipelineResult`

```python
run_id: str
connection_id: str
started_at: datetime
ended_at: datetime
status: RunStatus
schemas: list[SchemaResult]              = []
tables: dict[str, TableResult]           = {}   # keyed "schema.table"
metrics: list[DQMetric]                  = []   # canonical
issues: list[DQIssue]                    = []   # canonical
rules_run: list[RuleRunResult]           = []
dqt_version: str                         = ""
external_analyses: dict[str, dict[str, Any]] = {}
stage_errors: list[StageError]           = []
```

Two notes:

- `status` is derived from what actually happened, not hardcoded: a failure in
  the discover → profile → diagnose chain makes the run `"failed"`; any other
  stage failure — or a rule file that could not be loaded — makes it
  `"partial"`; otherwise `"success"` (`sql/pipeline.py::run`). `stage_errors`
  records each stage that did not complete as a `StageError` (`stage`,
  `message`, `exception_type`), which is what makes a non-`"success"` status
  explainable rather than merely reported. Failed and partial runs are
  persisted like any other. Tests:
  `tests/unit/sql/test_pipeline.py::TestRunReportsFailure` (`NEW-B`, landed).
- `external_analyses` is written only by bridge modules (`bridges/`) and **is
  read:** `reports.py::_external_section` renders a panel from it, omitted
  entirely when no bridge ran rather than rendered empty (`NEW-E`, fixed).
  Tests: `tests/unit/bridges/test_report_panel.py`.

### 2.2 `DQMetric`

```python
run_id: str
score: float
dimension: DQDimension | None = None
metric_name: str | None       = None
schema_name: str | None  = None
table_name: str | None   = None
column_name: str | None  = None
value: float | None      = None
metadata: dict[str, Any] = {}
```

Scope is implied by which of the three name fields are set: all `None` = global,
`schema_name` only = schema level, and so on.

`dimension` and `metric_name` are mutually exclusive and exactly one must be
set: `__post_init__` raises `ValueError` if both or neither are given, or if
`dimension` is outside the closed six-value set. A quality judgement carries
`dimension`; a raw measurement carries `metric_name` (`row_count`,
`table_count`, `column_count`, `average_completeness`, `max_age_days`, …). The
emitters agree now — `sql/metrics.py` and `sql/profiling.py` write
measurements to `metric_name` and judgements to `dimension`. This is the
`NEW-A` fix, and the same rules are enforced in the DDL (§4.2), so direct SQL
cannot store a row the model would refuse. Tests:
`tests/unit/common/test_models.py` (`test_dq_dimension_is_a_closed_literal`,
`test_an_unknown_dimension_is_rejected`,
`test_a_quality_score_carries_a_dimension_and_no_metric_name`,
`test_a_raw_measurement_carries_a_metric_name_and_no_dimension`),
`tests/unit/common/test_storage_constraints.py`.

`GROUP BY dimension` is sound again — but a dimension filter matches only
judgement rows; measurement rows have `dimension IS NULL`, and filtering them
out silently is the mistake to avoid when building scorecards.

### 2.3 `DQIssue`

```python
issue_id: str
run_id: str
dimension: DQDimension
severity: IssueSeverity
message: str
evidence: dict[str, Any] = {}
schema_name: str | None  = None
table_name: str | None   = None
column_name: str | None  = None
rule_name: str | None    = None
```

`rule_name` is `None` when the issue came from a diagnostic rather than a rule —
that is the discriminator between the two sources.

`evidence` is where a DBA's actual diagnosis happens. It must carry enough to act
on the issue without re-querying: counts, and sample values where they are not
sensitive. Never put credentials, DSNs, or full row dumps in it.

The one bounded exception, added 2026-12-14 (parity Phase 1.6b, extended
the same day by 1.6c): a rule that opts in with `params.sample_rows: true`
carries `evidence["sample_rows"]` — at most five rows of the failing
subset, an arbitrary bounded page (no ordering claimed), from the six
expressions whose violating rows the engine can name: NOT NULL, RANGE and
CONDITIONAL_NOT_NULL via a single portable WHERE clause; UNIQUE,
REFERENCE and REGEX via an extraction shape that mirrors their own count
(a window rank keeping exactly the count's "extra" rows, the reference
fragment's violation condition, the dialect's match predicate). The
table-level expressions are refused by name — their verdicts are about a
table, not rows. It is a decision the rule author makes per rule, not a
default: without the opt-in the evidence is exactly what it was, and the
bound is five rows per issue — an issue is per target, so the growth is
bounded by targets × five. The rows flow to the run store, the JSON export
and the HTML and PDF reports through the evidence itself; no consumer
knows what a sample is.

### 2.4 `SchemaResult` / `TableResult` / `ColumnResult`

Navigational views (see §1), each carrying its own `metrics` and `issues` lists.

- `SchemaResult`: `schema_name`, `tables: list[str]`, `metrics`, `issues`.
- `TableResult`: `schema_name`, `table_name`, `columns: list[ColumnResult]`,
  `metrics`, `issues`.
- `ColumnResult`: `schema_name`, `table_name`, `column_name`, `db_type` (raw DB
  type), `semantic_type: str | None`, `metrics`, `issues`. The design document
  names the field `type`; it is stored as `db_type` to avoid shadowing the
  Python built-in, and serialization layers map it back to `"type"` in external
  representations.

`semantic_type` is populated by the classification module
(`dqt/classification.py`, driven by `sql/semantic_typing.py`) when
`ClassificationConfig.enabled` is set — which it is not by default, because
classification is the only stage that reads real values rather than aggregates.
So it is `None` unless classification was asked for; when enabled, a column
that was examined and matched nothing is `"unknown"`, and one never examined is
absent. Tests: `tests/unit/sql/test_classification_runs.py`
(`TestItIsOffUnlessAskedFor`, `TestWhenEnabledItClassifies`).

### 2.5 `Rule` / `RuleResult` / `RuleRunResult`

`Rule` (dataclass): `name`, `dimension`, `severity`, `scope: RuleScope`,
`expression`, `params`.

`RuleResult` (per target): `run_id`, `rule_name`, `status: RuleStatus`,
`schema_name`, `table_name`, `column_name`, `details`.

`RuleRunResult` (per rule, summary): `run_id`, `rule_name`, `targets_checked`,
`targets_failed`, `targets_error`.

The `expression` field accepts exactly twenty-three values, normalised to upper
case and dispatched in `sql/rules.py`: nine column-level — `NOT NULL`,
`UNIQUE`, `RANGE`, `REGEX`, `REFERENCE`, `STRING_LENGTH` and `WHITESPACE`
(added 2026-12-30, parity DQT-03), `AGGREGATE_RANGE` and `MONOTONIC`
(added 2026-12-30, parity DQT-04) — eleven table-level
(`TABLE_LEVEL_EXPRESSIONS`) — `UNIQUE_TOGETHER`, `FOREIGN_KEY`,
`CONDITIONAL_NOT_NULL`, the three added 2026-12-13 (parity Phase 1.3a):
`FRESHNESS` (newest timestamp vs `max_age` + `unit`, minute/hour/day; naive
values read as UTC; an empty table is a finding), `ROW_COUNT` (absolute
`min`/`max` range; neither bound refused) and `SCHEMA_MATCH` (compares the
two tables' discovered column metadata — no query runs) — and `DATE_GAP`
(added 2026-12-15, parity Phase 1.3b: the business days missing from the
span between a date column's MIN and MAX; `params.column`,
`exclude_weekends`, `exclude_dates`; the one check whose verdict comes from
a bounded rows fetch — the day *set*, not a count — and the one table-level
count expression whose percent thresholds have a denominator, the business
days in the span) — and `COLUMN_ORDER` (added 2026-12-30, parity DQT-05:
one row's two columns compared under a closed operator map; NULLs on
either side are not violations) — and `TEMPORAL_WINDOW` and
`PARENT_COVERAGE` (both added 2026-12-30, parity DQT-06: the target joins
a second discovered table — a child event inside a parent window, and
every parent row with at least `min_children` child rows) — and
`SCHEMA_SPEC` (added 2026-12-30, parity DQT-07: the discovered columns
compared against `params.expected_columns`, zero queries) — and two cross-table reconciliation expressions (added
2026-12-13, parity Phase 1.2) — `ROW_COUNT_MATCH`, `AGGREGATE_MATCH` —
which compare a table against `params.reference_table` with an explicit
`tolerance` / `tolerance_percent` and, for the latter, `column` and
`aggregate` from the closed set SUM/AVG/MIN/MAX/COUNT. The column-level
family and the reconciliation pair are walked through for users in
`docs/GETTING-STARTED.md` §5, and every expression is enumerated in
`docs/00-START-HERE.md` §3.1. Unknown expressions
are rejected with an `error` issue rather than executed. **Preserve this.** It is
the single design decision keeping rule files from being arbitrary code
execution, and it should not be relaxed into a raw-SQL escape hatch without the
allowlist and privilege model described in `CONVENTIONS-DQT.md` §1 (S6). Tests:
`tests/unit/sql/test_rules.py` (including
`test_unknown_expression_produces_error_issue`),
`tests/unit/sql/test_table_rules.py` (the three original table-level
expressions; the reconciliation and volume/freshness ones have their own
files — `test_reconciliation_rules.py`,
`test_volume_freshness_schema_rules.py`),
`tests/unit/sql/test_rules_grouped.py` (`REFERENCE`),
`tests/unit/sql/test_reconciliation_rules.py` (the two reconciliation
expressions, including the empty-table verdicts and the live-localhost CLI
runs).
`tests/unit/sql/test_date_gap_rules.py` (the coverage walk: settled
semantics hand-derived from the seed, caps, refusals, driver-shape parsing,
CLI end-to-end), with the live engines in
`tests/integration/test_postgresql.py::TestDateGapOnPostgresql` and
`tests/integration/test_sqlserver.py::TestDateGapOnSqlServer`.

---

## 3. Config models (Pydantic v2)

### 3.1 `SamplingConfig`

```python
strategy: Literal["random", "first_n"] = "random"
limit: int = 10_000        # must be > 0; above the table's size reads everything
seed: int | None = None
```

Honoured by profiling: the pipeline passes `sampling` through to `SqlProfiler`,
which reads a bounded sample instead of every row and records that the profile
was sampled, so a reader never has to guess which kind of number they are
looking at. **Rules never sample** — deliberately: a profile is a description,
a rule is a verdict. A `seed` with `strategy="random"` is refused rather than
ignored (no dialect can seed one inside a single scalar subquery); with
`first_n` it is accepted and harmless. Tests:
`tests/unit/sql/test_sampling.py` (`TestProfilingHonoursTheSetting`,
`TestThePipelinePassesTheConfigThrough`,
`TestASampledNumberSaysSo`).

### 3.2 `RuleScope`

`schema_pattern`, `table_pattern`, `column_pattern`. Pattern matching selects the
targets a rule applies to.

Note the security implication: these patterns become identifiers in generated
SQL. They are exactly the input that `quote_identifier()` and strict validation
must cover (`DQT-02`).

### 3.3 `ConnectionConfig`

`id`, `dsn`, `read_only: bool = True`, `ssl`. A blank or whitespace-only `dsn`
is rejected by a field validator.

> `read_only` defaults to `True` and is **enforced at the connection layer**
> (`sql/_connect.py::get_connection`, the single place a user-database
> connection is opened): SQLite opens `file:<path>?mode=ro`, so a write raises
> `sqlite3.OperationalError`; PostgreSQL sets psycopg v3's `read_only`
> property on the connection before any transaction begins, which makes every
> subsequent transaction read-only at the server — and CI runs the four-hash
> proof against a live PostgreSQL 16 to show the guard and the server agree.
> SQL Server is the one dialect whose enforcement is **advisory**: a
> `read_only=True` connection
> there emits a `RuntimeWarning` — DQT still refuses to build mutating SQL, but
> the database will not stop a write that reaches it.
> `apply_cleansing` additionally refuses mutating operations on a read-only
> connection (`ReadOnlyViolationError`) before any statement is built, and
> `dry_run=True` is its default. Tests:
> `tests/unit/sql/test_read_only.py` (four-hash checksum proof,
> `TestFourHashChecksumProof`), `tests/unit/sql/test_connect.py`
> (`TestReadOnlyIsEnforcedOnEveryPath`, `TestAdvisoryReadOnlyIsAnnounced`),
> `tests/integration/test_read_only_proof.py`
> (`TestTheFourHashProofHoldsOnEveryServer` — live PostgreSQL and SQL Server;
> the SQLite proof is the unit-level one above).
> The two-connection split in `CONVENTIONS-DQT.md` §1 (S1) remains an open
> proposal, not a shipped mechanism.

### 3.4 `DQPipelineConfig`

`connection_id`, `include_schemas`, `exclude_schemas`, `include_tables`,
`exclude_tables`, `sampling`, `profiling`, `classification`, `timeliness`,
`monitoring`, `missingness`, `metric_thresholds`, `rule_files`. The five stage
configs (§3.6) are all optional; omitting one is meaningful, not a missing
default. A model validator refuses a config that both includes and excludes the
same schema or table name, and a field validator refuses `metric_thresholds`
outside `[0.0, 1.0]`.

`rule_files` is the executable-input surface. See `CONVENTIONS-DQT.md` §1 (S6).

### 3.5 `RuleConfig`

`name`, `dimension`, `severity`, `scope`, `expression`, `params`,
`thresholds: RuleThresholds | None = None`, `enabled: bool = True`,
`filter: RuleFilter | None = None` (the last three added 2026-12-14, parity
Phases 1.5a/1.5b; all optional, all frozen with dated comments in
`test_config_schema_frozen.py`). `RuleFilter` — `column`, `op` from the
closed `RuleFilterOp` set, `value` — narrows a rule to a row subset: the
engine runs the rule's aggregates inside a filtered derived table, so a
filtered rule pays its own scan and percent thresholds are of the filtered
population. v1: the four column-level count-based expressions; elsewhere
refused by name. The model refuses a value on a null operator or a missing
value on a comparing one, at config-load time. The serialized
form of `Rule`; this is what a YAML rule file deserializes into. A name
containing a space is refused, and non-numeric `params.min`/`params.max` are
refused before the query builder ever sees them.

`RuleThresholds` is the two-tier verdict ladder: `warn_at`/`fail_at`
(counts) and `warn_percent_at`/`fail_percent_at` (percentages of the
population the check evaluates). The engine applies it to the eight
count-based expressions only — reaching the fail bound reports at the
rule's severity, reaching only the warn bound reports at `"warning"`,
zero violations always pass, bounds are inclusive. Percent bounds are
refused for the table-level expressions (their aggregates compute no row
count), and the whole key is refused for expressions with their own knob
(FRESHNESS, ROW_COUNT, SCHEMA_MATCH, the reconciliation pair). The model
refuses an empty ladder, two bounds on one tier, boolean or negative
bounds, and an inverted same-kind ladder — at config-load time, so a
malformed file exits 3 rather than discovering its problem one target at a
time. `enabled: false` skips the rule before any compile; the run summary
still names it with zero targets, because a disabled rule is a decision the
rule file recorded and silence would repeat NEW-Q.

One honest note while here: the `Rule` dataclass (§2.5) is **not** on the
engine's path — `apply_rules` consumes `RuleConfig` directly. Its docstring
used to say rules were "converted to `Rule` instances by the rules engine",
which described a conversion that does not exist (BACKLOG NEW-R). Fixed
2026-12-21 by correcting the docstring to say what is true — `Rule` is the
domain shape the data model describes, and the engine evaluates `RuleConfig`
directly — rather than wiring a conversion that would change `apply_rules`'
frozen public surface for a field-for-field identical object.

### 3.6 Stage configs

The optional per-stage configs on `DQPipelineConfig`. Every one sets
`extra="forbid"`, and every key and default below is frozen by
`tests/unit/test_config_schema_frozen.py` — a default is what a config that
omits a key means, so changing one is a decision, not a refactor.

- `ProfilingConfig`: `distinct_counts: bool = True`,
  `approximate_distinct: bool = False`. Only SQL Server offers an estimating
  distinct count; asking elsewhere is harmless and yields the exact count.
- `ClassificationConfig`: `enabled: bool = False`, `sample_size: int = 1000`,
  `minimum_match_ratio: float = 0.8`, `persian_normalization: bool = False`.
  Off by default: it is the only stage that reads real values rather than
  aggregates, and the validators exist to recognise national IDs, IBANs and
  phone numbers.
- `TimelinessConfig`: `max_age_days: int` (required, `> 0`). Without it the
  age of the newest row is measured but never judged stale — there is no
  defensible default.
- `MonitoringConfig`: `max_score_drop: float` (required, in `(0.0, 1.0]`).
  Without it drift is recorded but not judged. Only drops are reported; a
  tolerance on the absolute change would alert whenever the data got cleaner.
- `MissingnessConfig`: `enabled: bool = False`, `top_patterns: int = 5`. Off by
  default: it costs a second scan of every table on top of profiling's.

---

## 4. Storage schema

SQLite via `common/storage.py` (`RunStore`). The DDL below is what the code
actually creates, at `SCHEMA_VERSION = 6`, stamped into `PRAGMA user_version`
after every statement has run. Since parity DQT-13 (2026-12-30) a store file
written by an older DQT *migrates*: `init_schema` carries a version-3-or-newer
store forward through the ordered, purely additive chain (`_MIGRATION_DDL`),
one transaction, every row intact; a store newer than the running DQT, one
below the baseline, or one that is not a readable database is refused as
`StorageError`. Tests:
`tests/unit/common/test_store_rule_results.py::TestTheSchemaVersionIsAnInteger`,
`tests/unit/common/test_storage_migration.py`.

The complete, current set is nine tables — `runs`, `run_metrics`,
`run_issues`, `run_rule_results`, `cleansing_plans`, `cleansing_log`,
`run_excluded_tables`, `run_table_probes`, `alert_state` — and the
authoritative list is exactly what `RunStore._current_ddl()` creates. §4.1–§4.4
document the core shapes; §4.5 documents the three the migration chain adds.

### 4.1 `runs`

```sql
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    ended_at      TEXT NOT NULL,
    status        TEXT NOT NULL
                  CHECK (status IN ('success', 'failed', 'partial')),
    dqt_version   TEXT NOT NULL DEFAULT ''
);
```

`dqt_version` records which DQT produced the run; empty means the result did
not state one, and it is never guessed from what happens to be installed.
Tests: `tests/unit/common/test_store_rule_results.py::TestRunsRecordWhichDqtProducedThem`,
`tests/unit/common/test_storage_constraints.py::test_runs_rejects_an_unknown_status`.

Note `ended_at NOT NULL` — a run cannot be persisted mid-flight. That is
survivable now that `run()` stamps `ended_at` before persisting whatever
status it derived (`failed` runs are persisted too), but a future
partial-result-persistence feature still has to respect it.

### 4.2 `run_metrics`

```sql
CREATE TABLE IF NOT EXISTS run_metrics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT    NOT NULL REFERENCES runs(run_id),
    schema_name TEXT,
    table_name  TEXT,
    column_name TEXT,
    -- Nullable: a raw measurement such as row_count is not a quality
    -- dimension. The CHECK keeps the closed set true in the database,
    -- not only in Python.
    dimension   TEXT
                CHECK (dimension IS NULL OR dimension IN (
                    'completeness', 'validity', 'uniqueness',
                    'consistency', 'referential_integrity', 'timeliness'
                )),
    metric_name TEXT,
    score       REAL    NOT NULL,
    value       REAL,
    metadata    TEXT    DEFAULT '{}',
    -- Exactly one of the two, mirroring DQMetric.__post_init__ so direct
    -- SQL cannot store a row the model would refuse to construct.
    CHECK ((dimension IS NULL) <> (metric_name IS NULL))
);
CREATE INDEX        IF NOT EXISTS idx_run_metrics_run_id       ON run_metrics(run_id);
CREATE INDEX        IF NOT EXISTS idx_run_metrics_identity     ON run_metrics(COALESCE(schema_name, ''), ...);
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_metrics_natural_key  ON run_metrics(run_id, COALESCE(schema_name, ''), ...);
```

`idx_run_metrics_natural_key` is `COALESCE`-based, which is the right call: the
scope columns are nullable, and a plain unique index over nullable columns would
not deduplicate in SQLite. It now coalesces `dimension` and `metric_name`
together, closing the duplicate-row hole that making `dimension` nullable would
otherwise open. This is what makes `save_run` idempotent — re-saving the same
run does not double the metrics. Do not "simplify" it away. `idx_run_metrics_identity`
is the non-unique sibling over the same columns without `run_id`, so following
one metric across runs can use it. Tests:
`tests/unit/common/test_storage_constraints.py`
(`test_run_metrics_rejects_a_dimension_outside_the_closed_set`,
`test_run_metrics_accepts_a_null_dimension_with_a_metric_name`,
`test_run_metrics_rejects_a_row_that_is_neither`,
`test_the_natural_key_still_prevents_duplicate_metrics`).

### 4.3 `run_issues`

```sql
CREATE TABLE IF NOT EXISTS run_issues (
    issue_id    TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES runs(run_id),
    schema_name TEXT,
    table_name  TEXT,
    column_name TEXT,
    -- An issue is always a judgement, so unlike a metric this stays
    -- NOT NULL: there is no measurement case here.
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
CREATE INDEX IF NOT EXISTS idx_run_issues_run_id ON run_issues(run_id);
```

The `CHECK`s on `dimension` and `severity` landed with `NEW-A`. Tests:
`tests/unit/common/test_storage_constraints.py`
(`test_run_issues_rejects_an_unknown_dimension`,
`test_run_issues_rejects_an_unknown_severity`).

Still missing: an index on `(run_id, severity, dimension)` — the UI's issue
list filters on exactly this (`ui/api.py::get_run_issues` →
`RunStore.load_issues`) and currently falls back to the `run_id` index plus a
scan.

### 4.4 Rule results and cleansing persistence

Both of these used to be missing and now exist — the cleansing tables landed
with `DQT-05`:

- **`run_rule_results`** — one row per `(run_id, rule_name)` with
  `targets_checked` / `targets_failed` / `targets_error`, each `CHECK (>= 0)`;
  zero is the value the table exists for, because a rule whose scope matches
  nothing reads exactly like a rule that passes. `save_run` writes
  `PipelineResult.rules_run` into it, and `load_rule_results` /
  `load_rule_history` read it back, so "which rule started failing last
  Tuesday" is answerable. Note it stores the per-rule *summary*; individual
  `RuleResult` rows are still not persisted. Tests:
  `tests/unit/common/test_store_rule_results.py::TestRuleResultsAreKept`,
  `TestRuleHistoryAcrossRuns`.
- **`cleansing_plans` + `cleansing_log`** — per
  `CONVENTIONS-DQT.md` §1 (S4), reversibility *is* the persisted log: the
  before-values must be stored before the forward statement runs. A plan is
  the addressable unit a reviewer approves (`plan_id`), with `configs`,
  `changes` and a `fingerprint` used to refuse a stale plan; `cleansing_log`
  rows key off `plan_id` and store `row_key`, `before_value` and `after_value`
  as JSON (raw writes could not store deduplicate's whole-row dict at all),
  which is what `revert` replays. The design note for the run reference —
  nullable with `ON DELETE SET NULL`, not `NOT NULL`, because an audit record
  must outlive the retention window of the run that triggered it — is
  implemented exactly as specified, on `cleansing_plans.run_id`. The
  quarantine operation (added 2026-12-14, parity Phase 1.7a) reuses the same
  shapes with no storage change: `before_value` is the whole moved row (as
  deduplicate's is), `after_value` is the evidence dict (destination, schema,
  reason) — so a revert replays from the log and works even if the
  destination table was altered since. Tests:
  `tests/unit/sql/test_deduplicate_plan_apply.py`,
  `tests/unit/sql/test_quarantine_plan_apply.py`,
  `tests/integration/test_cleansing_roundtrip.py` (apply/undo checksum),
  `tests/integration/test_cleansing_revert.py`.

### 4.5 Tables the migration chain adds

Three tables arrived after the version-3 core, each as one purely additive
step (the chain is git-verified additive — no column was ever altered):

- **`run_excluded_tables`** (v4) — one row per `(run_id, schema_name,
  table_name)` with the `reason` the include/exclude filters dropped it, so a
  run records what it skipped instead of the exclusion vanishing into the
  result. `save_run` writes `PipelineResult.excluded_tables`; the UI's run
  explorer reads it back.
- **`run_table_probes`** (v5) — one row per `(run_id, schema_name,
  table_name)` with the change gate's probe value (stringified `MAX(column)`),
  so the next run compares against what was recorded instead of re-deriving
  "nothing changed". Unknown is not "unchanged": the first run always profiles.
- **`alert_state`** (v6, parity DQT-13) — one row per alert identity
  (`alert_key`: action, connection, and dimension when grouped) with
  `last_sent_at` and `last_run_id`. The cooldown suppression's durable memory:
  a scheduled job is a fresh process each run, so the window has to outlive
  the process. Written only after a successful delivery (`record_alert_sent`,
  an upsert), read by `load_alert_last_sent`; a failed delivery is never
  recorded, so it is retried rather than suppressed by an alert that never
  arrived. Tests: `tests/unit/test_alerts.py::TestSuppressionAndGrouping`.

### 4.6 Retention

There is no retention policy and no pruning code — `storage.py` contains no
`DELETE` at all. A long-running monitoring deployment grows the store without
bound. Decide a policy before shipping monitoring (`NEW-F`): keep N runs, or
keep runs younger than D days, with per-connection granularity, and delete
through the foreign keys rather than around them.

---

## 5. Security conventions

- Credentials come from environment variables or secure config files. DQT must
  never write a DSN or password into a report, log, store row, or UI response.
- DQT should run with a read-only role: `SELECT` on target schemas, no
  `DELETE`/`UPDATE`/DDL on production data. The only exception is the separately
  credentialed `write_connection` in `CONVENTIONS-DQT.md` §1 (S1) — which does not
  exist yet.
- TLS options are configurable via `ConnectionConfig.ssl` where the driver
  supports them.
- `evidence` payloads are attacker-adjacent data rendered into HTML reports.
  Escape on render. A sample value from a profiled column can contain markup.
