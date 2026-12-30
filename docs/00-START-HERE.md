# DQT — Start Here

Entry point for the **`dqt` (SQL Data Quality Toolkit)** documentation. Read this
page before any other document in this set.

**Repository:** `alisadeghiaghili/data-quality-toolkit` · **Package:** `dqt` ·
**Version:** 1.17.0 (released; see `CHANGELOG.md`)

DQT is one of four repositories in the Aghili data ecosystem (`missingly`,
`veridist`, `distfitr`, `data-quality-toolkit`); `veridist` is the repository
GitHub renamed from `py-distfit-pro`. It is governed by that ecosystem's
engineering standard, which outranks everything in this directory.

---

## 1. Source-of-truth hierarchy

More than one document can describe the same rule. When they disagree, resolve
in this order — **higher wins, always**:

| Rank | Source | Authoritative for |
|---|---|---|
| 1 | **The source tree** (`src/dqt/`, `tests/`, `pyproject.toml`, `.github/workflows/ci.yaml`) | What the code *actually does*. No document overrides a read of the code. |
| 2 | **`AGENTS.md`** (this repo) — scope and non-goals section | Product decisions about what DQT is and is not. Outranks the ecosystem roadmap by that roadmap's own rule. |
| 3 | **`ROADMAP.md` §2.3 (non-goals) and §2.4 (honesty gate)** — ecosystem standard | The project-wide invariants. |
| 4 | **`ROADMAP.md` task bodies** — `DQT-01` … `DQT-09`, `ALL-01`, `DOC-01` … `DOC-04`, `ARC-01` | **The task list.** What to build, in what order, with what acceptance criteria. |
| 5 | **`ENGINEERING-STANDARDS.md`** — ecosystem standard | Layering, single-authority, docstring, and verification rules. |
| 6 | **`AGENTS.md`** — the rest of it | Enforceable working rules for this repo. |
| 7 | **`docs/HONESTY-GATE.md`** | What counts as evidence for a claim, specifically for DQT. The concrete, DQT-local instantiation of `ROADMAP.md` §2.4 — read it before writing any test that claims to verify a bug fix. |
| 8 | **`docs/CONVENTIONS-DQT.md`** | Scope, facet model, canonical vocabulary, supported dialects. Its §1 safety model is partly **proposal**, not settled — see `BACKLOG.md` §3. |
| 9 | **`docs/CONVENTIONS-DQT-data-model.md`** | Class shapes, the aggregation contract, the storage schema. |
| 10 | **`docs/BACKLOG.md`** | Defects with no roadmap ID yet, and open design questions. A supplement, not a task list. |
| 11 | **`docs/PLAN-TDD.md`** | A sequencing plan for turning `BACKLOG.md`/roadmap items into TDD units, in what order and why. Planning context, not a task list — see its own status header. |
| 12 | Everything else (`docs/dqt_*`, `docs/DQT-UI-Ecosystem.md`, `docs/guides/`) | Context, comparisons, design direction. Never normative. |
| 13 | Dated reviews (`DQT-critical-review.md`; the 2026-08-16 Persian document review) | Historical record only — **never** cite as current state. |

Three consequences worth stating explicitly:

- **The task IDs are `DQT-xx`, from the roadmap.** Do not invent a parallel
  numbering. If a defect has no ID, it goes in `BACKLOG.md` §2 with a `NEW-x`
  placeholder and gets a real ID from the roadmap owner.
- **`AGENTS.md` and the ecosystem standard are not duplicated here.** They live
  where they are enforced. These documents reference them and never restate a
  rule. Two copies of a rule is one rule and one future bug.
- **Nothing here substitutes for reading the code.** Every status claim in §3 was
  verified by reading source on the date stamped there. Statuses rot.

---

## 2. What is in this doc set

```
docs/
  00-START-HERE.md                  ← you are here
  HONESTY-GATE.md                   ← what counts as evidence, made concrete for DQT
  BACKLOG.md                        ← defects with no roadmap ID; open questions
  PLAN-TDD.md                       ← sequencing plan for TDD units; not a task list
  CONVENTIONS-DQT.md                ← scope, vocabulary, safety model, statuses
  CONVENTIONS-DQT-data-model.md     ← classes, aggregation contract, storage
  METRICS-FA.md                     ← every data-quality metric, with the reason
                                       for each formula; Persian, descriptive
  DQT-UI-Ecosystem.md               ← UI screens and design direction
  dqt_ecosystem.md                  ← where DQT sits among adjacent tools
  dqt_competitors.md                ← capability floor + honest gap analysis
  dqt-reference-sources.md          ← external reading, with relevance notes
  guides/
    GUIDE-dqt-architect.md          ← how to reason about backend/data changes
    GUIDE-dqt-ui-designer.md        ← how to reason about UI changes
```

**On `METRICS-FA.md`:** descriptive, not normative — it explains *why* each
metric has the formula it has, and where the honest gaps are. The normative
vocabulary remains `CONVENTIONS-DQT.md` §0.1. The `-FA` suffix follows the
existing convention for Persian documents in this repo (`DQT-Critical-Review-FA.md`).

**On `guides/`:** reference documents, not installed tooling. Prose you read when
working on the relevant area; no runtime effect. They were previously named
`SKILL-*`, which implied a registered capability that does not exist.

Two dated reviews sit outside this set: `DQT-critical-review.md` in the repo root
(execution-based, 2026-08-11) and a Persian document review (2026-08-16, kept in
the project space). Both record why several conventions read as they do. **Never
cite either as current state.** Two claims in the Persian review have since been
superseded: it marked the legacy `src/data_quality_toolkit/` package "probably
gone" as an inference (now verified absent), and it left `src/dqt/ui/` unread
(now read — see §3).

---

## 3. Verified state — 2026-12-21, `main` at `423c487`

> **How to read this section.** Every line below was checked against the source
> tree on the date stamped above. Statuses rot, and this section is the one
> that claims precedence over the rest of the set — so if you are reading it
> later than the stamp, re-run the gates in §5 step 6 before trusting a word
> of it. §3.4 records what the previous version of this section got wrong, and
> why that direction of error is the dangerous one.

**Version 1.17.0.** 2062 tests collected; 1988 passing, 74 skipped. Every skip
is environment-conditional — no `DQT_POSTGRES_TEST_DSN` or
`DQT_SQLSERVER_TEST_DSN`, or an optional extra that is not installed — and each
carries its reason in the skip message. (Counts re-run 2026-12-28 on
`feat/dq-assurance`: all gates green, line coverage 96.6%, diff coverage 100%.)

**Re-verified 2026-12-21** against `main` at `423c487`: every gate re-run
green (ruff, format, mypy strict, the architecture and documentation audits,
the full suite and the acceptance suite); every test file named in §3.1
confirmed to exist; the expression closed set, the storage tables and
the six dimensions re-counted against the code. Four test paths in §3.1 were
wrong or directory-ambiguous and are corrected to their real locations — three
live under `tests/unit/common/`, and one is an integration test that was
listed among unit files. §3.2's gaps and §3.3's non-problems re-checked and
still accurate. This is the drift the section exists to catch, caught by the
section's own rule.

### 3.1 Works, and is tested

Each bullet names the test or job that holds it. Nothing here is marked done
without one.

- **Schema discovery, profiling, diagnostics** — `sql/schema_discovery.py`,
  `sql/profiling.py`, `sql/diagnostics.py`. Profiling is single-pass per table
  (added 2026-12-30, parity DQT-11: the same one query also computes
  type-gated counters — zeros / negatives / stddev for numeric, empty-string
  counts and length bounds for text — and `extract_patterns` opt-in
  character-class format masks that keep Persian digits distinct from ASCII).
  Dependency discovery is opt-in beside it (parity DQT-12, 2026-12-30:
  `sql/dependencies.py`, clean-room set-based UCC and `X -> Y` FD discovery
  with g1 violation counts, bounded by `max_fd_columns`; NULLs not
  special-cased in v1). Held by `tests/unit/sql/test_profiling.py`,
  `test_diagnostics.py`, `test_schema_discovery.py`, `test_profiling_cost.py`,
  `test_rich_profiling.py`, `test_dependency_discovery.py`.
- **Rules engine** — twenty-three expressions over a closed set; an unknown one
  is rejected rather than executed (`sql/rules.py`). Column-level:
  `NOT NULL`, `UNIQUE`, `RANGE`, `REGEX`, `REFERENCE`, `STRING_LENGTH`
  (character length within `params.min`/`params.max`; NULLs are never
  violations; the length comes from the dialect, so trailing spaces count
  honestly on every engine), `WHITESPACE` (closed `params.mode`:
  `leading_or_trailing`, `blank_only`, `internal_double`),
  `AGGREGATE_RANGE` (`params.func` from AVG/SUM/MIN/MAX within
  `params.min`/`params.max`; an empty or all-NULL column is a named
  finding, never a silent pass) and `MONOTONIC` (the column ascends or
  descends relative to `params.order_by` under a closed `params.direction`;
  one `LAG` window, one scan; quarantine refuses it by name, because
  moving rows moves the order). Table-level:
  `UNIQUE_TOGETHER`, `FOREIGN_KEY`, `CONDITIONAL_NOT_NULL`, `FRESHNESS`
  (newest timestamp vs `max_age` + `unit`; an empty table is a finding, not
  a crash), `ROW_COUNT` (absolute `min`/`max` range; neither bound is
  refused), `SCHEMA_MATCH` (compares the two tables' discovered column
  metadata — no query runs), `DATE_GAP` (added 2026-12-15, parity 1.3b:
  business days missing from a date column's coverage between its MIN and
  MAX — `exclude_weekends` / `exclude_dates` remove days from the count; an
  empty table is a finding, like FRESHNESS), `COLUMN_ORDER` (added
  2026-12-30, parity DQT-05: one row's `left_column <op> right_column`
  over a closed operator map; NULLs on either side are not violations;
  filterable, sampleable, quarantinable, one scan), `TEMPORAL_WINDOW`
  (added 2026-12-30, parity DQT-06: a child's `event_column` within a
  parent's `start_column`/`end_column` window — either bound optional, a
  NULL upper bound an open interval, orphans excluded because
  `FOREIGN_KEY` owns them) and `PARENT_COVERAGE` (added 2026-12-30,
  parity DQT-06: every parent row has at least `min_children` matching
  child rows; one correlated aggregate, no rows materialised), and
  `SCHEMA_SPEC` (added 2026-12-30, parity DQT-07: the table matches
  `params.expected_columns` — `{col: {type?, nullable?}}` plus
  `allow_extra_columns`; zero queries, the SCHEMA_MATCH shape), and
  `KEY_DIFF` (added 2026-12-30, parity DQT-10: two tables compared key by
  key on `params.key_columns` and `reference_table`, counting keys missing
  in target, extra in target, and value mismatches over `compare_columns`,
  with a duplicate-key guard).
  Cross-table reconciliation:
  `ROW_COUNT_MATCH`, `AGGREGATE_MATCH` (SUM/AVG/MIN/MAX/COUNT against a
  reference table, with `tolerance` / `tolerance_percent`; added 2026-12-30,
  parity DQT-09: per-side `source_filter` / `reference_filter` through the
  closed operator set, `group_by` segmentation reporting the worst ten
  mismatching groups, and `reference_connection` — a named read-only
  secondary connection from `DQPipelineConfig.reference_connections`, each
  side one read-only aggregate compared in `Decimal`, the group set capped
  at 10 000).
  Count-based rules also carry an optional two-tier `thresholds` ladder
  (`warn_at`/`fail_at` counts or percents — added 2026-12-14, parity Phase
  1.5a) and an `enabled` switch; a `--fail-on error` gate ignores the warn
  tier. A `filter` (added 2026-12-14, parity Phase 1.5b) narrows a rule to
  a row subset through a closed set of operators — a rule file narrows
  rows, it does not write SQL; v1: the four column-level count-based
  expressions, refused by name elsewhere. `params.sample_rows` (added
  2026-12-14, parity Phase 1.6b) opts a rule into carrying up to five
  failing rows in its evidence — flowing to the store, the JSON export,
  the HTML report's issues section and the PDF's sample blocks; covers
  NOT NULL / RANGE / CONDITIONAL_NOT_NULL / UNIQUE / REFERENCE / REGEX
  (1.6c, same day: UNIQUE's window keeps exactly the count's "extra"
  rows; REFERENCE samples through the fragment's own condition; REGEX
  through the dialect's predicate), table-level expressions refused by
  name. `params.sentinels` (added 2026-12-30, parity DQT-02) widens a NOT
  NULL rule's missing-value predicate with up to 64 coded values —
  uniform strings or uniform finite numbers, everything else refused
  loudly by name — through one shared parameterized predicate across the
  count, the sample and the quarantine move, so the counted, sampled and
  moved sets are the same rows; without the key the SQL is byte-identical.
  `group_by` (added 2026-12-30, parity DQT-08) turns a count-based rule
  into a *segmented* check: the violation count is evaluated per group in
  one `GROUP BY` pass, and the finding reports the total number of failing
  groups plus the worst ten in `evidence["failing_groups"]` — never one
  query per group, so the cost is constant in group cardinality. At most
  four columns; the count-based expressions only (`FRESHNESS` excluded on
  purpose — its verdict is a client-side date comparison that a bounded
  grouped total cannot carry); refused by name elsewhere, and `sample_rows`
  is refused with it.
  Held by `test_rules.py`,
  `test_table_rules.py`, `test_knowledge.py`, `test_sql_injection.py`,
  `test_reconciliation_rules.py`, `test_cross_connection_reconciliation.py`,
  `test_volume_freshness_schema_rules.py`,
  `test_threshold_rules.py`,
  `tests/unit/common/test_rule_thresholds_models.py`, `test_rule_filter.py`,
  `test_sample_rows.py`, `test_not_null_sentinels.py`,
  `test_string_hygiene_rules.py`, `test_aggregate_range_monotonic.py`,
  `test_column_order.py`, `test_cross_table_rules.py`,
  `test_schema_spec_rule.py`, `test_odcs_contracts.py`,
  `test_group_by_rules.py`, `test_key_diff_rule.py`,
  `tests/unit/sql/dialects/test_char_length_sql.py`.
- **`regex` on every dialect** (DQT-04) — SQLite gets a registered Python `re`
  callback, PostgreSQL its native `~`, and SQL Server is refused with a named
  error rather than reporting a false result. Held by `test_rules.py`.
- **Storage (`RunStore`)** — SQLite, with `runs`, `run_metrics`, `run_issues`,
  `run_rule_results`, `cleansing_log`, `run_excluded_tables`,
  `run_table_probes` and `alert_state` (the exact current set is what
  `_current_ddl()` creates). Since parity DQT-13 (2026-12-30) the store
  migrates forward: `init_schema` carries a v3-or-newer store through the
  ordered, purely additive chain with every row intact, and refuses only a
  newer or unrecognisable store (`StorageError`). Held by
  `tests/unit/common/`, including `test_storage_migration.py`.
- **Config loading** — Pydantic v2 validation, `${VAR}` expansion, and unknown
  keys refused. Held by `tests/unit/common/test_config_loader.py`,
  `test_config_schema_frozen.py`.
- **Cleansing** (DQT-05) — the `cleanse_plan` / `cleanse_apply` / `revert`
  triple, with a persisted log, an apply-time fingerprint check, and a
  revert-time staleness check that refuses to overwrite post-apply edits
  (NEW-N). The legacy `apply_cleansing` is deprecated and warns. The fourth
  operation (added 2026-12-14, parity Phase 1.7a) is **quarantine**: rule-
  invalid rows are *moved* to a DBA-owned destination table with their
  reason, reversibly — DQT performs no DDL (`quarantine_ddl()` generates the
  destination; plan-time validation refuses a missing or incompatible one
  with the DDL in the error). Covers NOT NULL / RANGE /
  CONDITIONAL_NOT_NULL (1.7a) and UNIQUE / REFERENCE / REGEX (1.7b, same
  day: UNIQUE moves every member of a duplicate group; REFERENCE through
  the rule fragment's own condition, so the moved set is the counted set;
  REGEX through the dialect's predicate); table-level expressions refused
  by name.
  Held by `test_cleansing.py`, `test_deduplicate_plan_apply.py`,
  `tests/integration/test_cleansing_roundtrip.py`, `test_revert_stale_check.py`,
  `test_quarantine_plan_apply.py`.
- **Read-only enforcement** (DQT-03) — SQLite opens `mode=ro`; PostgreSQL sets
  a read-only transaction; SQL Server is advisory and *probes the login's real
  write permissions* — a verified read-only login opens silently, a writable
  one is warned at with the permissions named. Proven by a four-hash checksum
  in `tests/unit/sql/test_read_only.py` and by live-server jobs in CI,
  including `tests/integration/test_mssql_readonly_login.py` for both
  directions of the probe.
- **Run status is derived, not constant** (NEW-B) — `failed` when a chaining
  stage broke, `partial` when a facet did, `success` otherwise, with
  `stage_errors` naming what broke. Held by `test_pipeline.py`.
- **Exit codes** (DQT-06) and an **exception hierarchy** (DQT-09) —
  `exit_codes.py`, `exceptions.py`. Held by `test_exit_codes.py`,
  `test_cli_exit_codes.py`, `test_exception_hierarchy.py`.
- **Monitoring and drift** — `sql/monitoring.py` compares a run against the
  stored previous one and reports falls only. Since parity DQT-12 it also
  carries `compare_runs(store, base_run_id, target_run_id)`: a two-run diff
  (schema, row counts, column stats, issues appeared vs resolved) read from
  the store, rendered bilingually by `reports.render_diff_html` and surfaced
  as `dqt diff-runs`. Since parity DQT-14 (2026-12-30) it also carries
  `anomaly_issues(...)`: the `sql/anomaly.py` statistical engine judges each
  metric against the distribution of its last `window_size` stored runs
  (z-score / MAD / EWMA / relative-rate / same-weekday bands, stdlib-only) and
  stays silent below `min_history_runs` rather than inventing a verdict; the
  trends chart draws each series' own spread as a band. Held by
  `test_drift_detection.py`, `test_run_comparison.py`,
  `test_anomaly_detection.py`.
- **Six quality dimensions** — completeness, uniqueness, validity,
  timeliness, referential_integrity and consistency are all emitted. (This
  bullet read "accuracy" until 2026-12-13; the closed set in
  `common/models.py::DQDimension` and the storage `CHECK` have always said
  `referential_integrity` — the document was the stale side, and a rule
  file written from it would have had its issues silently dropped at
  persistence. BACKLOG NEW-Q and NEW-Y were fixed 2026-12-15: `RuleConfig`
  refuses an out-of-set dimension at construction, and `save_run` raises on
  a constraint violation and rolls back instead of dropping the row;
  `DQIssue.dimension` is annotated with the closed `DQDimension` literal —
  the mypy-level guard, runtime staying at the two loud ends.) Held
  by `test_validity_and_timeliness.py`,
  `test_uniqueness_and_consistency.py`,
  `tests/unit/common/test_models.py` (dimension guard),
  `tests/unit/common/test_storage.py` (save strictness).
- **Reporting** — HTML always; PDF behind the `pdf` extra, with a packaged font
  and Persian shaping. The HTML report is bilingual (1.15.0): `language="fa"`
  renders right-to-left in the `dqt.i18n` glossary with database identifiers
  wrapped left-to-right; `dqt profile --language` drives both artifacts. Held
  by `test_pdf_report.py`, `test_report_charts.py`, `test_report_contract.py`,
  `test_report_language.py`.
- **UI** — a read-only FastAPI dashboard over `RunStore`: six frozen JSON
  endpoints and six HTML screens, refusing to bind a non-loopback address
  without an explicit flag. Held by `tests/unit/ui/`.
- **i18n** — English and Persian, with RTL. Held by `test_i18n.py`.
- **Contract conversion** — `contracts.py` converts ODCS v3 documents to
  `list[RuleConfig]` and back (added 2026-12-30, parity DQT-07); the seven
  supported checks, and both refusal directions (unsupported ODCS check;
  unexpressible rule), are held by named tests. Held by
  `tests/unit/test_odcs_contracts.py`.
- **Bridges** — `missingly` and, since parity DQT-15 (2026-12-30), `veridist`
  behind `bridges/`, optional; DQT is fully usable without either. Each is
  imported lazily and reached only through its bridge, and `arch_audit.py`
  refuses an import of a sibling anywhere outside `bridges/`. The veridist
  bridge fits a distribution to a sampled column (optional right-censoring via
  a status column) and the report renders the fit under "Distribution fit".
  Held by `tests/unit/bridges/`.
- **MCP server** — `dqt mcp --store PATH` runs a stdlib-only Model Context
  Protocol server (JSON-RPC 2.0 over stdio) with five read-only tools (list
  runs, run summary, issues, fleet health, suggested rules). Read-only is
  structural: the server module's import graph cannot reach cleansing, proven
  by an AST check and a subprocess assertion in `test_architecture.py`. Held
  by `tests/unit/test_mcp_server.py`.
- **CLI** — `dqt profile`, `dqt check`, `dqt serve`, `dqt suggest-rules`,
  `dqt diff-runs` and `dqt mcp`, each executed end-to-end against a real SQLite
  file with its exit code checked, not only through the test suite. `suggest-rules`
  (added 2026-12-13, parity Phase 1.4; store mode and YAML output added
  2026-12-21, parity follow-ups) derives candidate rules from a profile —
  NOT NULL for complete columns, UNIQUE for keys, REFERENCE for string enums,
  RANGE for numeric bounds — and writes a file for review; nothing is
  applied. Since 1.16.0 it also derives from a run store (`--from-store`:
  the most recent run's stored statistics, no enum suggestions — the store
  holds measurements, not values) and writes JSON or YAML (`--format`, or
  inferred from a `.yaml`/`.yml` output path). Since parity DQT-12
  (2026-12-30) `--discover-dependencies` adds `UNIQUE_TOGETHER` candidates
  for composite keys found by discovery (live mode only), and `diff-runs`
  compares two stored runs as a text summary or a bilingual HTML diff
  (`--language fa` renders right-to-left) — an inspection command, not a
  gate. `check` and `profile` also export the whole run as machine-readable
  JSON (`--json-out`, added 2026-12-14, parity Phase 1.6a), and the HTML
  report carries a Rule Verdicts section with the threshold tiers. Held by
  `tests/unit/test_suggest_rules.py`, `tests/unit/test_suggest_store_format.py`,
  `tests/unit/sql/test_run_export.py` and
  `tests/unit/sql/test_run_comparison.py`.
  Since parity DQT-15 (2026-12-30) `profile` also carries `--bridge-missingly`
  and `--bridge-veridist TABLE.COLUMN`, folding a sibling analyser's findings
  into the report (held by `tests/unit/test_cli_bridges.py`).
- **Outbound alerts** — webhook actions with a trigger ladder (`all` /
  `on_failure` / `on_critical_failure` / `warning`), a bounded JSON payload,
  and URL masking so a webhook token never reaches a log. Since parity
  DQT-13 (2026-12-30) a scheduled job's repeated identical failures are
  suppressed inside a durable `cooldown_seconds` window (`alert_state`,
  schema v6), optionally grouped per DQ dimension (`group_by_dimension`);
  failed deliveries are retried, never suppressed. Stdlib-only. Held by
  `tests/unit/test_alerts.py`, including a live localhost server
  end-to-end, a full CLI run, and the suppression contract.
- **CI** — ruff, format, mypy `--strict`, the documentation and architecture
  audits, unit tests behind a 95% floor, SQLite integration, and live
  PostgreSQL 16 and SQL Server 2022 containers whose jobs **fail if their suite
  skips**. Matrix: Python 3.11, 3.12 and 3.14.

### 3.2 Known gaps

The honest list. Each is tracked, and none is described elsewhere as closed.

- **SQLite `regex` rules do not scale.** `REGEXP` is a Python callback invoked
  per row, so a regex rule there is a full scan with per-row overhead. Use
  PostgreSQL's native operator at size. A documented limit, not a defect.
- **PostgreSQL and SQL Server are covered only by their own CI jobs.** Locally,
  and in the unit job, those tests skip for want of a server. The dialect
  modules are therefore measured less thoroughly than SQLite's.
- **Approximate distinct is dialect-dependent.** SQL Server has
  `APPROX_COUNT_DISTINCT`; SQLite and PostgreSQL return `None` and DQT falls
  back to an exact count, which is the safe direction.
- **No email or retries on alerts.** Webhook delivery is best-effort: a
  failed delivery is reported on stderr and the run's exit code is
  unchanged, never retried; email is absent. (Suppression and grouping were
  listed here too until 2026-12-30, when parity DQT-13 landed them: durable
  cooldowns and per-dimension grouping through the store's `alert_state`
  table — which migration v6 added for exactly this. Held by
  `tests/unit/test_alerts.py`.)

### 3.3 Confirmed *not* problems

Recorded so they are not re-investigated:

- No duplicate `.github/workflows/ci.yml`. Only `ci.yaml` exists.
- The legacy `src/data_quality_toolkit/` pandas package is gone; the tree
  contains only `src/dqt/`.
- `black` is not used. `ruff format` replaces it.
- The coverage gate is **95**, set in `pyproject.toml` alone. No command in this
  repository passes `--cov-fail-under`, because a flag overrides the config
  silently. `tests/unit/test_coverage_gate.py` holds that, and
  `tests/unit/test_docs_match_the_code.py` now holds `AGENTS.md` and `README.md`
  to it as well.
- `run()` cannot reach a cleansing mutation, structurally rather than by
  default: `tests/unit/test_architecture.py::TestProfilingCannotMutate` and
  `tools/arch_audit.py` both enforce it.
- Identifier quoting comes from the dialect a caller is holding, never from
  `sql/_identifiers.py`, whose name-based fallback defaults to SQLite.
  `tests/unit/test_architecture.py::TestQuotingComesFromTheLiveDialect` fails on
  the fallback import.

### 3.4 What this section got wrong, and why the direction matters

This section was frozen at 2026-08-17 while the project moved through ten
releases. An audit on 2026-12-13 found almost every entry in its defect list
had been fixed and merged, and the document still described them as open:
"`regex` does not work at all on SQLite", "cleansing is neither reversible nor
persisted", "run status is always `success`", "PostgreSQL is untested in CI",
"no exit-code contract", "the UI has no tests". It also cited two commits,
`a1f6ce7` and `7ae3fdc`, as the fixes for DQT-02 and DQT-03 — **neither exists
in this repository**. The real merges are `e72d93d` (DQT-02, PR #3) and
`1b3f917` (DQT-03, PR #4); both are verified ancestors of `HEAD`.

The stale direction is the one to watch. A document that says a working feature
is missing does not merely fail to inform — it tells a future agent to rebuild
something that exists, or to delete it, and it says so from the page that
claims precedence over everything else. The false-"done" failure this
repository was founded on at least produced a loud crash. This one produces
confidence.

Statuses were re-verified against the tree on 2026-12-13. Re-verify before
trusting them later.
## 4. Doc drift

**None of the three files this section used to name is behind any more.** It
claimed `README.md` described DQT as a pandas DataFrame utility, and that
root-level `CONVENTIONS-DQT.md` and `CONVENTIONS-DQT-data-model.md` predated the
current model. The README was corrected by `DQT-01`, and the two root-level
conventions files no longer exist — the only copies are the ones under `docs/`,
which is where this document's own hierarchy has always pointed.

What *was* behind, and is the reason this section is worth keeping: the status
content of `docs/CONVENTIONS-DQT.md` §3 and §5,
`docs/CONVENTIONS-DQT-data-model.md`, and this file's own §3. All three were
re-verified against the tree on 2026-12-13.

The lesson is the one `AGENTS.md` already states: a document is not "up to date"
because its version number was bumped. `DQT-01` updated the version string in
this file's header and left 150 lines of August statuses beneath it, so the
document looked current while describing a project ten releases old. A version
badge is not a status check.

Two rules for keeping this true:

- When a contract changes, update the document **in the same session**. Never
  edit a document to match broken code — fix the code, or mark the claim
  planned and say so.
- When you change something a document asserts, grep the document set for the
  old claim. `tests/unit/test_docs_match_the_code.py` now holds `AGENTS.md`,
  `README.md`, this file and `docs/CONVENTIONS-DQT.md` to the numbers and
  phrases that have already gone stale once; extend it when a new one does.

---

## 5. How to start a work session

1. **Read the roadmap first** — §0 (agent contract), §2.3 (non-goals), §2.4
   (honesty gate), §3 (definition of done), and your task's body. Then
   `ENGINEERING-STANDARDS.md` in full.
2. **Re-measure the baseline** before changing anything: test count, collected
   count, lint and type error counts. Report any discrepancy against the
   roadmap's recorded numbers *before* proceeding.
3. **Pick a `DQT-xx` task** and respect its dependencies. Do not fix defects
   outside your task — list what you noticed and fix none of it.
4. **Back every claim with an external, executable ground truth** — see
   `docs/HONESTY-GATE.md` for what qualifies in this repo specifically. A
   passing self-referential unit test is not evidence. A docstring is never
   evidence.
5. **For any bug or security fix, prove the test catches the bug:** revert the
   fix, run the new test, show it fails; restore the fix, show it passes. Paste
   both transcripts. `docs/HONESTY-GATE.md` §2 has the exact four steps.
6. **Run the gates** and paste real output:

   ```bash
   python tools/doc_audit.py --root . --path src/dqt --style google --require-example
   python -m pytest --no-header
   python -m pytest --collect-only -q | tail -1     # must not decrease
   python -m ruff check src/ tests/
   python -m ruff format --check src/ tests/
   python -m mypy src/dqt/ --strict
   ```

7. **Report in the roadmap's format** — including `UNTESTED CODE PATHS`,
   `CLAIMS I WEAKENED OR REMOVED`, and `WHAT I DID NOT DO`. A task reported
   `BLOCKED` honestly is a better outcome than one completed by lowering its bar.
8. **Update docs in the same session** if a contract changed. Never edit a
   document to match broken code — fix the code, or mark the claim planned and
   say so.
