# DQT — SQL Data Quality Toolkit (CONVENTIONS)

> **Normative for scope, vocabulary, and safety.** Where this document and a
> lower-ranked one disagree, this one wins — see `00-START-HERE.md` §1 for the
> full hierarchy. Where this document and the **code** disagree, the code wins
> and this document is the bug.
>
> This document does **not** restate the rules in the repository's `AGENTS.md`
> (SQL-safety enforcement, the no-untested-status rule, the four gates). Those
> live next to the code they govern and are referenced, never copied.
>
> **What to build next is the ecosystem `ROADMAP.md` (`DQT-01` … `DQT-09`), not
> here and not `BACKLOG.md`.** This document says what is true and what is
> allowed. `BACKLOG.md` records only defects that have no roadmap ID yet.
>
> **Part of §1 below is a proposal, not a settled requirement.** Sections marked
> ⚖ describe a safety design that differs from what `DQT-03` actually shipped.
> Those are owner decisions, open in `BACKLOG.md` §3. Do not implement one by
> assuming it was decided.

**Package:** `dqt` · **Repository:** `alisadeghiaghili/data-quality-toolkit` ·
**Version:** 1.17.0 · **Statuses verified:** 2026-12-21 at `53193bb`

Sibling packages:

- `dqt` — SQL DB Data Quality Toolkit (DBA-focused).
- `missingly` — Missing Data Toolkit (missingness analysis and imputation).

Relationship: independent sister packages. DQT MAY call `missingly` or other
analyzers through optional bridge modules. DQT core MUST NOT import `missingly`
and MUST remain fully usable without it.

Scope: **data quality only** — no service/performance monitoring, no
masking/compliance, no MDM/golden record.

---

## 0. Canonical Vocabulary

### 0.1 Data-quality dimensions (closed set)

Exactly six dimensions exist. This list is closed. Adding a seventh requires
editing this section first.

| Identifier (snake_case, canonical) | Meaning |
|---|---|
| `completeness` | Presence of values (NULL / empty / placeholder analysis). |
| `validity` | Conformance to a format, domain, range, or semantic type. |
| `uniqueness` | Absence of unintended duplicates for a key or key set. |
| `consistency` | Agreement between related values within or across tables. |
| `referential_integrity` | Child rows resolve to existing parent rows. |
| `timeliness` | Freshness of data relative to a configured reference timestamp. |

Rules:

- The identifier above is the ONLY spelling permitted in code, configs, storage,
  reports, and the API. No spaces, no title case, no synonyms.
- MUST be implemented as a closed `DQDimension` type exported from `dqt`, and
  enforced with a `CHECK` constraint in the storage layer.
- **`timeliness` requires an explicitly configured reference timestamp column.**
  If none is configured for a table, the dimension MUST be *skipped* — no metric
  emitted. It MUST NOT be scored 1.0 by default. A dimension nobody measured is
  not a dimension everybody passed.

> **⚠ Honoured for `DQMetric` since `NEW-A` (2026-09-05); for `DQIssue` at
> load time, storage time, and — since 2026-12-15 (`NEW-Q`, `NEW-Y`) — at
> the type level.** `DQMetric.dimension` is `DQDimension | None` — the
> closed six-value `Literal`, exported from `dqt` — with raw measurements
> moved to a separate `metric_name` field; `__post_init__` enforces exactly
> one of the two, and the storage DDL carries `CHECK` constraints on
> `run_metrics.dimension`, `run_issues.dimension`, `run_issues.severity` and
> `runs.status` (`tests/unit/common/test_storage_constraints.py`). A
> `RuleConfig` with an out-of-set `dimension` is refused at construction
> (exact match, like the CHECK), and `save_run` raises on a constraint
> violation and rolls the save back — the silent-drop path is closed at
> both ends. The type level followed the same day: `DQIssue.dimension` is
> annotated `DQDimension`, so `mypy --strict` catches a bad value in typed
> caller code before it can reach `save_run`. Runtime enforcement stays
> where the data-model document puts result-value constraints — emitting
> code and the storage CHECK — and both ends are loud.

### 0.2 Severity (closed set)

`info` · `warning` · `error` · `critical`

### 0.3 Run status (closed set)

`success` · `partial` · `failed` — semantics in the data-model document.

> All three are reachable (`NEW-B` is fixed): `run()` derives the status from
> per-stage outcomes — a stage that could not run at all fails the run, a
> stage that ran but skipped part of its input degrades it to `partial`.
> Tested in `tests/unit/sql/test_pipeline.py`
> (`test_a_failed_run_is_still_persisted`,
> `test_a_missing_rule_file_downgrades_to_partial`,
> `test_a_broken_facet_is_persisted_as_partial`,
> `test_a_persistence_failure_is_reported_as_a_failed_run`).

---

## 1. Safety Model (normative — read before implementing anything that writes)

This section supersedes any earlier text implying that cleansing and read-only
operation coexist without qualification. They do not. This is how they are
reconciled.

### ⚖ S1. Two connection roles *(proposal — see `BACKLOG.md` §3, Q4)*

- `read_connection` — **default and mandatory.** Requires only `SELECT` on the
  target schemas. Every stage except cleansing MUST use this connection and MUST
  NOT be able to reach a write-capable connection.
- `write_connection` — **optional, explicitly configured, separately
  credentialed.** Only `dqt.sql.cleansing` may use it. If it is absent, cleansing
  in `apply` mode MUST fail loudly rather than fall back to `read_connection`.

Rationale: separating *credentials*, not just intent, is what makes the read-only
guarantee auditable by a DBA who is not reading DQT's source.

**Status:** `DQT-03` instead enforces read-only on a single connection, and
that is merged (`1b3f917`, PR #4). Enforcement now lives in the dialect layer
(`sql/dialects/base.py::ReadOnlyEnforcement`): SQLite opens `mode=ro`
(`DRIVER_ENFORCED`), PostgreSQL opens a read-only session (`DRIVER_ENFORCED`),
SQL Server sets an ODBC access-mode *hint* (`ADVISORY`); on that dialect DQT
additionally *probes* the open connection (`Dialect.probe_read_only`,
`fn_my_permissions` at the database scope) and reports the finding with the
`RuntimeWarning` — or stays silent when the probe verifies the login holds no
write permission. `examples/mssql_read_only_login.sql` sets such a login up;
`tests/integration/test_mssql_readonly_login.py` proves both directions
against a live server. `ReadOnlyViolationError` is raised
independently in `sql/cleansing.py` before any statement is built. Test-backed
by `tests/unit/sql/test_read_only.py` and by the four-hash live-server proof
in `tests/integration/test_read_only_proof.py`, which CI runs against
PostgreSQL and SQL Server. The two-connection split above is a stronger
proposal that has not been adopted, and it interacts with `DQT-08`'s driver
decision.

### S2. Cleansing execution modes *(settled 2026-08-26 as Q2; implemented by `DQT-05`)*

`cleansing.mode` is one of:

- `plan` — **default.** Computes the change set, produces `CleansingLog` entries
  and an executable SQL script (forward + undo). Executes **nothing**.
- `apply` — executes the change set. Requires ALL of:
  1. `cleansing.mode: apply` set in a config file — never inferable from a default,
  2. a configured `write_connection`,
  3. an explicit CLI opt-in (`--apply-cleansing`),
  4. a preceding `plan` run whose `plan_id` is passed in.

**Status: implemented 2026-09-05 by `DQT-05`.** `cleanse_plan()` computes and
persists a change set without mutating, `cleanse_apply(plan_id)` replays that
stored plan, and `revert(plan_id)` replays its log backwards. A plan carries a
fingerprint of the rows it was computed against and applying a stale plan is
refused, because a plan approved against one state must not execute against
another — the log would otherwise record before-values that no longer describe
what was there. Applying twice is refused for the same reason, and so is
reverting a plan whose rows were edited after it was applied: `revert` checks
every logged change against the live data before writing anything, because
otherwise the undo would destroy later edits while reporting success (NEW-N,
held by `tests/unit/sql/test_revert_stale_check.py`).

Of the four conditions above, 1 and 4 are enforced: an `apply` needs a
`plan_id` from a prior `plan`, and it cannot be reached by default because
there is no default that reaches it. Conditions 2 and 3 are subsumed — with no
cleansing stage in `run()`, `dqt profile` cannot cleanse at all, so `--commit`
was removed rather than made load-bearing. Its only remaining effect would have
been to open a writable connection to a database DQT never writes to.

### S3. `cleanse` is not part of the default pipeline *(settled 2026-08-26 as Q1; implemented by `DQT-05`)*

`DQTPipeline.run()` MUST NOT invoke cleansing. Cleansing is a separate entry
point (`cleanse_plan()` / `cleanse_apply()`).

A profiling run must never be capable of mutating the database it profiles.

**Status: implemented (`DQT-05`).** There is no cleansing stage in `run()`.
`sql/pipeline.py` imports no cleansing entry point, and `DQTPipeline` exposes
no `cleanse` method at all. This is enforced structurally, not by convention:
`tests/unit/test_architecture.py::TestProfilingCannotMutate` fails the build
if `pipeline.py` imports `cleanse_plan` / `cleanse_apply` / `revert` or
regains a `cleanse` attribute — separation of paths, not defence in depth.
The read-only enforcement of §1 S1 remains as a second, independent layer.

### S4. Definition of "reversible"

An operation may be called reversible only if it emits a machine-executable
`undo_statement` restoring the prior state, persisted to the `cleansing_log`
table **before** the forward statement executes.

A log that merely records enough for a human to reconstruct the change by hand is
an **audit trail**, not reversibility. Both are required; they are different
requirements and MUST NOT be conflated in docs or docstrings.

### S5. Transaction and blast-radius rules

- One transaction per (table, operation). Commit per unit — never one giant
  transaction across the run.
- Every `apply` operation MUST enforce a configurable `max_affected_rows` ceiling
  (default 10 000) and abort the unit if exceeded.
- ⚖ **`DELETE` as a cleansing primitive** — **DECIDED 2026-12-21** (owner
  delegation; record: `engineering-docs/data-quality-toolkit/docs/decisions/001`):
  `DELETE` is **not banned**. It stays for `deduplicate` only — logged with the
  whole row, guarded by `not_null_guard`, revertible, and gated behind the
  deliberate plan/apply sequence. **Quarantine is the default path for
  rule-invalid rows**: data is set aside with evidence and a reason, and nothing
  is destroyed. The original proposal (ban in favour of mark/quarantine) rested
  on `DELETE` being irreversible; since DQT-05/NEW-N it is not, and a ban would
  change tested behaviour for no safety gain. `mark-in-place` remains a separate
  open owner decision (it requires DDL on the source table — invariant 3).

### S6. Threat model for rule files

**A rules YAML/JSON file is executable input with database privileges. Treat it
as code, not configuration.** It MUST come from the same trust boundary as the
application's own source — never user upload, never an untrusted repository.

Implementation obligations:

- **All identifiers** (schema, table, column) MUST pass through a per-dialect
  `quote_identifier()` and a strict validation pattern before interpolation.
  Direct f-string interpolation of an identifier is a defect.
- **All literals** — `range` bounds, lookup values, every parameter from a rule
  file — MUST be bound parameters.
- **No raw-SQL rule type** until a reviewed allowlist and a documented privilege
  model exist. The current design — four fixed expressions, unknown expressions
  rejected — is correct and MUST be preserved.
- Config loaders expand environment variables. Documented consequence: a rule
  file can read any environment variable visible to the process. Never run DQT
  with secrets in the environment that the rule author should not see.

> **⚠ Violated on `origin/main` historically; fixed and merged.** `range`
> bounds were f-string-interpolated and table identifiers were not fully
> quoted — `DQT-critical-review.md` §1.3 reproduced a working exploit.
> `DQT-02` fixes both: every rule literal is a bound parameter and every
> identifier goes through the live dialect's quoting path. Merged via PR #3
> (`e72d93d`); the exploit reproduction and the regression tests are in
> `tests/unit/sql/test_sql_injection.py`.

---

## 2. Facets Model

Every feature MUST map to at least one facet, or be rejected as out of scope.

| Facet | Module | Responsibility | State |
|---|---|---|---|
| Profiling | `sql/profiling.py` | SQL-level column/table statistics. | Column statistics (min/max/mean, distinct counts incl. an approximate-distinct path), null counts; unit-tested (`NEW-C` fixed) |
| Diagnostics | `sql/diagnostics.py` | Map statistics to `DQIssue` per dimension. | All six dimensions: completeness/uniqueness/consistency here, referential integrity in `sql/referential.py`, validity and timeliness via pipeline checks; unit-tested (`NEW-C` fixed) |
| Rules | `sql/rules.py` | Declarative constraints, column and table level. | Table scope implemented (`UNIQUE_TOGETHER`, `FOREIGN_KEY`, `CONDITIONAL_NOT_NULL` — `test_table_rules.py`); cross-table reconciliation added 2026-12-13 (`ROW_COUNT_MATCH`, `AGGREGATE_MATCH` against a reference table with explicit tolerance — `test_reconciliation_rules.py`, live-server classes in CI); volume/freshness/schema verdicts added 2026-12-13 (`FRESHNESS`, `ROW_COUNT`, `SCHEMA_MATCH` — `test_volume_freshness_schema_rules.py`); date coverage continuity added 2026-12-15 (`DATE_GAP` — `test_date_gap_rules.py`); `regex` on SQLite is a per-row Python callback and does not scale |
| Cleansing | `sql/cleansing.py` | Plan/apply repair with undo statements. | `cleanse_plan`/`cleanse_apply`/`revert` with a persisted plan and log; stale plans and double-apply refused; unit- and integration-tested, incl. round trips against live servers in CI (`DQT-05`) |
| Metrics | `sql/metrics.py` | Quantitative scores per table/column/dimension. | Run-level metrics plus per-dimension roll-ups; unit-tested (`NEW-A`, `NEW-C`) |
| Monitoring | `sql/monitoring.py` | Trends and drift of DQ metrics over time. | Drift detection implemented (`monitor()` annotates deltas, `drift_issues()` reports falls past tolerance) and wired into `run()`; unit-tested (`test_drift_detection.py`) |
| Knowledge/Domain | `sql/knowledge.py` | Reference data for validation and correction. | built and tested (`NEW-K`): `REFERENCE` rule over a reference table (anti-join) or an inline list, with opt-in Persian folding. DQT ships no reference *data* — see the module docstring for why. Lives under `sql/` with the other facets that compile SQL. |
| Classification | `classification.py` | Semantic typing (email, phone, IBAN, national id). | built and tested; wired into the pipeline (`classify_columns` stage, `sql/semantic_typing.py`) |
| Missingness (internal) | `sql/missingness.py` | Null counts, ratios, co-occurrence patterns. | counts, ratios and co-occurrence patterns (off by default); unit-tested (`test_missingness_patterns.py`) |
| Imputation (external) | `bridges/` | Delegated to `missingly` et al. Never reimplemented. | bridge built (`B1`-`B3`); imputation itself still external by design |
| Reports | `sql/reports.py` | HTML/PDF scorecards, bilingual EN/FA. | HTML and PDF (PDF behind the `pdf` extra); the HTML report is bilingual since 1.15.0 (`language="fa"` renders right-to-left in the `dqt.i18n` glossary); unit-tested (`test_html_builder.py`, `test_report_contract.py`, `test_report_charts.py`, `test_report_language.py`, `test_pdf_report.py`) |
| Viz/UI | `viz.py`, `ui/` | Charts, dashboards, DBA-facing screens. | `viz.py` built and tested (`VIZ-1`; `tests/unit/test_viz.py`): chart primitives returning SVG plus a text equivalent, pure, no plotting library. `ui/api.py` and `ui/app.py` exist and are tested (`tests/unit/ui/`), with server-rendered screens. `docs/PLAN-VIZ-UI.md` settles the stack — inline SVG from `viz.py`, no plotting library, no SPA; the plan's Jinja2 templates were **reversed 2026-09-05** (this facet has to work with no extras installed), and rendering is shared through the dependency-free `dqt._html` element builders used by both the static report and the server-rendered pages. |

Out of scope, permanently:

- Service/performance monitoring (latency, CPU, wait stats, uptime).
- Masking/compliance (masking policies, compliance audit trails).
- MDM / golden record.
- Reimplementing `missingly` algorithms.

**Disambiguation:** "monitoring" in DQT means tracking *data-quality metrics*
over time. Where competitor documentation uses "latency" or "freshness" as a
pipeline indicator, that maps to our `timeliness` dimension — a property of the
*data*, not of the *service*. Do not let shared vocabulary pull service metrics
into scope.

---

## 3. Supported Platforms (normative)

| Dialect | Status in 1.16.0 | Notes |
|---|---|---|
| SQLite | Supported — development and test target | Used by unit and integration tests. |
| PostgreSQL | Supported — primary production target | `postgres` extra. Tested in CI: the `test-postgres` job runs the integration suite, the read-only proof and the cleansing round trip against a live PostgreSQL 16 service container, and fails the build if the suite skips (`.github/workflows/ci.yaml`). |
| MySQL | **Not supported** | No driver, no discovery implementation. |
| SQL Server | Supported | `sqlserver` extra (`pyodbc`, plus a system ODBC driver pip cannot install). Tested in CI: the `test-sqlserver` job installs `msodbcsql18` and runs the integration suite and the read-only proof against a live SQL Server 2022 container, no-skip-guarded. |

Rules:

- No document, docstring, or README may claim support for a dialect not marked
  Supported above.
- DQT talks to databases through **DB-API 2.0 drivers directly**. SQLAlchemy is
  **not** a dependency. Any convention assuming a SQLAlchemy `Engine` is withdrawn.
- The dialect abstraction (`dqt/sql/dialects/`) exists and owns identifier
  quoting, parameter style, the read-only incantation, regex matching and
  introspection. Adding a database means registering a dialect, never editing
  branches across the codebase; `tools/arch_audit.py` enforces this in CI.
- The `postgres` extra installs `psycopg[binary]` only — `psycopg2-binary` was
  removed and `DQT-08` is closed. The `sqlserver` extra installs `pyodbc` and
  additionally requires the system ODBC driver.

---

## 4. Evidence rule for status claims

The full rule — what counts as evidence in this repo, worked examples per
subsystem, and the mandatory fail→pass proof for any fix — lives in
`docs/HONESTY-GATE.md` and is not repeated here. The one-line version: **a claim
must be backed by an external, executable ground truth, and a passing
self-referential unit test is not one.**

File size is not evidence. A commit message is not evidence. A docstring is not
evidence; docstrings in this repository have described behaviour that had never
been executed. Where a claim is untested, mark it as such rather than softening
the wording — "implemented" and "works" are different words for a reason.

### 4.1 Docstring policy

**Style: Google, English only.** This is fixed per repo by the ecosystem standard
and must not be churned — `missingly` and `py-distfit-pro` use NumPy/numpydoc,
`distfitr` uses roxygen2, DQT uses Google. Do not "harmonize" them.

Every public symbol needs a one-line summary ending in a period; **every**
parameter documented with type, default, and boundary behaviour; `Returns` naming
each key or field for dict/tuple returns; `Raises` for every exception type
raised directly; and a **runnable** `Example`.

A docstring may only describe behaviour covered by a passing test. If you write
"reversible", "auditable", or give an example return value, a test must verify
that exact claim — otherwise mark it aspirational or do not write it. Docstrings
in this repository have described behaviour that had never been executed.

Comments explain **why**, never what. A comment recording an empirical finding —
"verified: sqlite3 raises OperationalError for `PRAGMA table_info(?)`" — is high
value; keep those.

The gate is `tools/doc_audit.py`, which supports ratchet mode against a recorded
baseline. It runs in CI's docs job; `DOC-01` stays open until the other two
ecosystem repos wire it too, and paying down the baseline debt is `DOC-02`.

---

## 5. Status Register

Current state per area, as of the verification date in the header. This is a
register, not a plan — for what to do about it, and in what order, see
`BACKLOG.md`.

State is given for **`origin/main`**. Where a fix exists but is unpushed, the
table says so — see `BACKLOG.md` §1.

| Area | State on `origin/main` | Task |
|---|---|---|
| Rules engine — `not_null`, `unique`, `range` | Works, tested | — |
| Rules engine — `regex` | Was dead on SQLite (emitted `NOT REGEXP ?` with no `create_function` registered anywhere, so every regex rule yielded a permanent false `error`). Fixed and merged (`DQT-04`): `dqt.sql.dialects.sqlite` registers the callback and owns the compiled-pattern cache. Remains a per-row callback, so it does not scale — prefer PostgreSQL's native `~` at size | `DQT-04` |
| Rules engine, table scope | Works — `CONDITIONAL_NOT_NULL` rides in the same aggregate statement as column-level rules; `UNIQUE_TOGETHER` and `FOREIGN_KEY` pay for a one-row derived-table statement of their own (NEW-P fixed 2026-12-15: a scalar subquery answered zero rows on an empty table, so the empty case is now a verdict — unit-tested, `test_table_rules.py::TestEmptyTablesGetVerdicts`) | — |
| Rules engine, cross-table reconciliation | **Added 2026-12-13** (parity Phase 1.2): `ROW_COUNT_MATCH` / `AGGREGATE_MATCH` (SUM/AVG/MIN/MAX/COUNT) compare a table against `params.reference_table` with explicit `tolerance`/`tolerance_percent`; the one-row derived-table shape answers on empty tables (the NEW-P trap, avoided by design); evidence is JSON-coerced at the source (the NEW-AF class). Unit-tested (`test_reconciliation_rules.py`) and live-server-tested in CI for PostgreSQL and SQL Server | — |
| Rules engine, volume/freshness/schema | **Added 2026-12-13** (parity Phase 1.3a): `FRESHNESS` (newest timestamp vs `max_age`+`unit`; naive = UTC; empty table is a finding), `ROW_COUNT` (absolute range; neither bound refused), `SCHEMA_MATCH` (discovered-metadata comparison, no query). Unit- and CLI-tested (`test_volume_freshness_schema_rules.py`) | — |
| Rules engine, date coverage | **Added 2026-12-15** (parity Phase 1.3b): `DATE_GAP` — the business days missing from a date column's coverage between MIN and MAX (a *business*-day gap, so a business-days-only table reports no weekend noise). `params.exclude_weekends` (bool) and `params.exclude_dates` (bounded, strict ISO-8601, ASCII digits — a Persian-digit date is refused by name) remove days from the count. The day *set* is fetched by one bounded statement — new dialect capability `bounded_distinct_select_sql` (`SELECT DISTINCT TOP (n)` in T-SQL; `DISTINCT ... LIMIT n` elsewhere; no shared string suffix composes both) — because the exclusion algebra must know which excluded days also carry rows. The walk is capped at 36,600 days and refuses by name beyond it. Type gate `supports_date_gap`, per dialect: PostgreSQL/SQL Server walk true `date` only (timestamps refused by name, not truncated); SQLite walks orderable types under the ISO-text convention. Empty table / all-NULL is a finding, not a crash; percent thresholds have their denominator (business days in the span). Unit-, CLI- and live-server-tested (`test_date_gap_rules.py`; integration `TestDateGapOnPostgresql` / `TestDateGapOnSqlServer`) | — |
| Rules engine, threshold ladders | **Added 2026-12-14** (parity Phase 1.5a): `RuleConfig.thresholds` (`RuleThresholds` — warn/fail bounds as counts or percents of the checked population) tiers the nine count-based expressions' verdicts (`DATE_GAP` joined 2026-12-15); zero violations always pass; warn tier reports at `"warning"` regardless of the rule's severity; malformed ladders are config errors (exit 3). `RuleConfig.enabled: false` skips a rule before compile, visibly (zero-target summary row). `--fail-on error` ignores the warn tier — tested end-to-end. Model + engine + frozen-config tests: `test_rule_thresholds_models.py`, `test_threshold_rules.py` | — |
| Cleansing, quarantine | **Added 2026-12-14** (parity Phase 1.7a, extended same day by 1.7b): the fourth operation moves rule-invalid rows (`NOT NULL`/`RANGE`/`CONDITIONAL_NOT_NULL` in 1.7a; `UNIQUE`/`REFERENCE`/`REGEX` in 1.7b — UNIQUE moves every member of a duplicate group, REFERENCE through the rule fragment's own violation condition so the moved set is the counted set by construction, REGEX through the dialect's predicate) to a DBA-owned destination with evidence, reversibly through the same plan/apply/revert cycle. DQT performs no DDL — `quarantine_ddl()` generates the destination (dialect-owned type-exact copy + evidence columns) and plan-time validation refuses a missing/incompatible destination with the DDL in the error. Atomic move; NEW-N covers moved rows; PK required. Table-level expressions refused by name — their verdicts are about a table, not rows. New dialect capability `quarantine_table_ddl`. Unit + live-server round-trip tested | — |
| Rules engine, row filter | **Added 2026-12-14** (parity Phase 1.5b): `RuleConfig.filter` (`RuleFilter` — column + closed operator set + bound value) narrows a rule to a row subset; aggregates run inside a filtered derived table (reconciliation precedent — the rule pays its own scan; identical filters share it). Empty subset = verdict, not error; percent thresholds are of the filtered population. v1: NOT NULL/UNIQUE/RANGE/REGEX, refused by name elsewhere. `RuleFilter` frozen with a dated comment. Unit-tested (`test_rule_filter.py`) | — |
| Rules engine, sample failing rows | **Added 2026-12-14** (parity Phase 1.6b, extended same day by 1.6c): `params.sample_rows` opts a rule into `evidence["sample_rows"]` — up to five rows of the failing subset via one bounded read through the dialect's `limited_select_sql`, flowing to store/JSON export/HTML+PDF report through the evidence itself. Opt-in (no silent evidence growth), bounded (arbitrary page), matching (sample predicate mirrors the aggregate's — filtered subsets, RANGE's NULL exclusion). Covers NOT NULL/RANGE/CONDITIONAL_NOT_NULL (1.6b) and UNIQUE/REFERENCE/REGEX (1.6c: UNIQUE's window keeps exactly the count's "extra" rows; REFERENCE samples through the fragment's own violation condition; REGEX through the dialect's predicate); table-level expressions refused by name. The PDF report renders the samples as blocks under the issues table. Sample-query failure fails the check — no silent second verdict. Unit-tested (`test_sample_rows.py`) | — |
| Rules engine, segmented checks | **Added 2026-12-30** (parity DQT-08): `RuleConfig.group_by` (at most four non-empty-string columns — frozen with a dated comment) turns a count-based rule into a *segmented* check: the violation count is evaluated per group in one `GROUP BY` pass, reported as the total failing groups plus the worst `MAX_GROUP_EVIDENCE` (10) groups in `evidence["failing_groups"]`, each with its group values, row count and violation count. Two statements — a one-row summary and a bounded top-10 fetch through the dialect's `limited_select_sql` — both built from the one grouped subquery, constant in group cardinality (a `CountingConnection` test proves the cost does not grow with the group set); the group set is never materialised on the client. Groupable: NOT NULL / UNIQUE / RANGE / REGEX / CONDITIONAL_NOT_NULL / COLUMN_ORDER / ROW_COUNT / STRING_LENGTH / WHITESPACE. FRESHNESS is excluded on purpose — its verdict compares each group's newest timestamp against now in Python, so an exact grouped total would need every group's newest value on the client (the unbounded set this forbids) or engine-specific date arithmetic. `sample_rows` is refused with `group_by`; group columns are checked against the discovered table, so an injection string is a named error and the table survives. Unit-tested (`test_group_by_rules.py`) | — |
| Rules engine, cross-connection / grouped / filtered reconciliation | **Added 2026-12-30** (parity DQT-09): `ROW_COUNT_MATCH` / `AGGREGATE_MATCH` gain `params.source_filter` / `params.reference_filter` (the closed `RuleFilter` operator set — zero raw SQL), `group_by` segmentation (the total mismatching groups plus the worst ten in `evidence["mismatched_groups"]`), and `params.reference_connection` naming a `DQPipelineConfig.reference_connections` entry — a second, **read-only** connection (enforced at config load; DQT opens it itself, so a writable reference is refused). The two sides become one read-only aggregate query each, compared in Python on `Decimal` (never float drift on financial sums), with the group cardinality capped at 10 000 distinct groups — a side exceeding it is refused loudly, never materialised. The plain scalar same-connection case keeps the proven CROSS JOIN. Unit-tested (`test_cross_connection_reconciliation.py`) | — |
| Rule-file SQL safety | **Fixed and merged** (PR #3, `e72d93d`): rule literals bound, identifiers quoted through the live dialect. Exploit reproduction and regression tests in `tests/unit/sql/test_sql_injection.py` | `DQT-02` |
| `read_only` enforcement | **Enforced per dialect** (`sql/dialects/base.py::ReadOnlyEnforcement`): SQLite `mode=ro`, PostgreSQL read-only session, SQL Server advisory ODBC hint plus a login-permission probe (`RuntimeWarning` only when the login can write, silent when verified); `ReadOnlyViolationError` raised before any mutating statement. Unit- and live-server-tested (`test_read_only.py`, `test_read_only_proof.py`, `test_mssql_readonly_login.py`) | `DQT-03` |
| Cleansing persistence and `revert` | **Implemented** (`DQT-05`): `cleanse_plan`/`cleanse_apply`/`revert`; `cleansing_plans` and `cleansing_log` tables in `RunStore`; stale plans and double-apply refused. Unit- and integration-tested (`test_deduplicate_plan_apply.py`, `test_cleansing_revert.py`, `test_cleansing_roundtrip.py`) | `DQT-05` |
| Pipeline orchestration | Works. Q1 settled 2026-08-26: no cleansing stage in `run()`, enforced structurally by `test_architecture.py::TestProfilingCannotMutate` | — |
| Pipeline error handling | **Fixed** (`NEW-B`): per-stage error capture into `stage_errors`; status derived as `failed`/`partial`/`success`; tested in `test_pipeline.py` | `NEW-B` |
| Exit-code contract | **Implemented** (`DQT-06`): `dqt.exit_codes` (`ExitCode`, `decide_exit_code`), `--fail-on` on `profile` and `check`; tested (`test_exit_codes.py`, `test_cli_exit_codes.py`) | `DQT-06` |
| Exception hierarchy | **Implemented** (`DQT-09`): `dqt.exceptions` rooted in `DQTError`, exported from `dqt`; tested (`test_exception_hierarchy.py`) | `DQT-09` |
| Profiling | Column statistics (min/max/mean, distinct counts incl. an approximate path), null counts. Unit-tested (`test_profiling.py`, `test_column_statistics.py`, `test_approximate_distinct.py`) | `NEW-C` |
| Diagnostics | All six dimensions: completeness/uniqueness/consistency in `diagnostics.py`, referential integrity in `referential.py`, validity and timeliness via pipeline checks. Unit-tested | `NEW-C` |
| Dimension vocabulary | **Enforceable since `NEW-A`**: closed `DQDimension` type exported from `dqt`, `metric_name` separated, `CHECK` constraints in the DDL. Remaining gap: `DQIssue.dimension` is still free-form `str` at the type level | `NEW-A` |
| Metrics | Run-level metrics plus per-dimension roll-ups. Unit-tested (`test_metric_rollups.py`, `test_dimension_score_fallback.py`) | `NEW-A`, `NEW-C` |
| Monitoring | **Implemented** (`NEW-G`): `monitor()` annotates deltas from store history, `drift_issues()` reports falls past tolerance; wired into `run()`. Unit-tested (`test_drift_detection.py`) | `NEW-G` |
| Storage (`RunStore`) | Works, tested. `CHECK` constraints on status/dimension/severity; `cleansing_plans` and `cleansing_log` tables present (`test_storage_constraints.py`) | `NEW-A`, `DQT-05` |
| Public API surface | Matches reality — pinned exactly by `test_public_api_surface.py` | — |
| CLI | `dqt profile`, `dqt serve`, `dqt check`, `dqt suggest-rules`; exit-code contract via `--fail-on`. Tested (`test_cli.py`, `test_cli_serve_and_check.py`, `test_cli_exit_codes.py`, `test_suggest_rules.py`, `test_suggest_store_format.py`) | — |
| HTML report | Self-contained, score bars, severity badges, plus a printable PDF sibling behind the `pdf` extra. Unit-tested (`test_html_builder.py`, `test_report_contract.py`, `test_pdf_report.py`) | `NEW-C` |
| UI backend | FastAPI over a read-only data layer with server-rendered screens (runs, columns, rules) and a JSON API. Unit-tested (`tests/unit/ui/`) | `NEW-D` |
| Bridges to `missingly` | Built and unit-tested (`B1`-`B3`). `sample_table` reads a bounded sample, `run_missingly` normalises `pct_miss` to a 0-1 ratio, and the HTML report renders an attributed panel, so `external_analyses` is read. Not wired into `DQTPipeline.run()`: a bridge is called explicitly, never implicitly | `NEW-E` closed |
| CI | Works: ruff, ruff format, mypy strict, pytest at a 95% floor set in `pyproject.toml`, plus a docs job running `arch_audit.py` and `doc_audit.py`, and live PostgreSQL/SQL Server jobs. Python 3.11/3.12/3.14 | — |
| PostgreSQL in CI | **Present**: `test-postgres` runs the integration suite, the read-only proof and the cleansing round trip against a live PostgreSQL 16 container; the job fails if the suite skips | — |
| Two PostgreSQL drivers installed | **One**: `psycopg[binary]` only; `psycopg2-binary` removed | `DQT-08` closed |
| Unit test coverage | The six `NEW-C` modules (profiling, diagnostics, metrics, monitoring, schema_discovery, reports) all have unit tests | `NEW-C` fixed |
| Docstring compliance | Gate wired into CI: the docs job runs `tools/doc_audit.py --style google --require-example`. `DOC-01` stays open until the other two ecosystem repos wire it too; `DOC-02`'s baseline debt remains | `DOC-01`, `DOC-02` |
| Architecture / layering | **Enforced in CI**: the docs job runs `tools/arch_audit.py` at zero tolerance; the tool itself is covered by `test_arch_audit.py` | `ARC-01` |
| README and repo description | Corrected: version, Python badge and coverage badge are pinned to the code by `test_docs_match_the_code.py`; dialect claims match §3 | `DQT-01` |

### Public API surface — currently exported from `dqt/__init__.py`

`FAIL_ON_CHOICES`, `ExitCode`, `CleansingError`, `ConfigurationError`,
`ConnectionConfigError`, `DQTError`, `ReadOnlyViolationError`,
`RuleEvaluationError`, `__version__`, `decide_exit_code`, `IssueSeverity`,
`RuleStatus`, `RunStatus`, `SemanticType`, `ClassificationResult`,
`ColumnResult`, `DQIssue`, `DQDimension`, `DQMetric`, `StageError`,
`DQTPipeline`, `PipelineResult`, `Rule`, `RuleConfig`, `RuleResult`,
`RuleRunResult`, `RuleScope`, `SamplingConfig`, `SchemaResult`, `TableResult`,
`ConnectionConfig`, `DQPipelineConfig`, `classify_column`,
`classify_column_name`, `classify_value`, `normalize_persian_text`,
`from_dsn`, `from_yaml_config`, `load_connection`, `load_pipeline`,
`load_rules`, `load_rules_from_files`.

Pinned exactly — equality, not containment — by
`tests/unit/test_public_api_surface.py`.

`DQDimension` shipped with `NEW-A` and is exported. Still to add when the
backing types exist, and not before: `RuleSet`, `DomainConfig`.

`ClassificationResult` moved out of that list on 2026-09-04: `classification.py`
now exists with a passing test suite behind every symbol above. The individual
detectors (`is_valid_iranian_national_id`, `is_valid_sheba`, `is_valid_iban`,
`is_iranian_mobile_number`, `is_iranian_landline_number`, `is_shamsi_date`,
`is_email_address`) are public on `dqt.classification` but deliberately **not**
re-exported at top level — they are the facet's own vocabulary, and promoting
them is a decision to take when something outside the facet needs them.

**Standing rule:** never export a name with no real type behind it. A public API
that lies is worse than a small one.

---

## 6. Withdrawn / Closed Items

Recorded so future sessions do not resurrect them.

| Item | Resolution |
|---|---|
| Delete duplicate `.github/workflows/ci.yml` | Closed — does not exist. Only `ci.yaml`. |
| Wire `cleanse` into `DQTPipeline.run()` | **Withdrawn** — violates §1 (S3). The stage has been removed from `run()`; `TestProfilingCannotMutate` forbids it coming back. |
| Investigate legacy `src/data_quality_toolkit/` package | Closed — verified absent; the tree contains only `src/dqt/`. |
| Orphaned `tests/test_visualization_heatmap.py` | Closed — does not exist. |
| `from_sqlalchemy_engine()` | Withdrawn — SQLAlchemy is not a dependency (§3). |
| `black` in CI | Withdrawn — `ruff format` is used instead. |
| 90% coverage gate | Withdrawn — the gate is 95% (`fail_under = 95` in `pyproject.toml`) and CI enforces that floor with no command-line override. To change it, change the gate first, then the document. |
| Python 3.9–3.13 CI matrix | Withdrawn — the matrix is 3.11, 3.12 and 3.14, matching `requires-python` and the trove classifiers. |
| `DQMetrics` (plural) in the public API | Withdrawn — never existed. The class is `DQMetric`. |
| "Avoid full-table scans" as guidance | Withdrawn — unimplementable as written; replaced by the sampling and budget work in `NEW-F`/sampling (no ID yet). |
| `src/dqt/ui/` is unverified | Closed — read on 2026-08-17, when it was a FastAPI skeleton over a read-only data layer with no tests and no frontend. Both have since landed; see §5. |
| A DQT-local task numbering (`B1`…`B15`) | Withdrawn — the ecosystem `ROADMAP.md` already defines `DQT-01`…`DQT-09`. A second numbering is the same defect this document set exists to prevent. |
| "Four rule expressions work" | Restored — all four work. `regex` on SQLite was fixed by `DQT-04`; the claim was withdrawn while it was broken. |
