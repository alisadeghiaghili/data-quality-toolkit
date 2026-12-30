# DQT Ecosystem Matrix

> *Verified against the repository on 2026-12-30 at commit `ef5aad2` (version `1.17.0`). Statuses rot — re-check before relying on one.*


> **Reading this matrix honestly.** Three changes from earlier revisions,
> each moving the DQT side toward the code rather than the plan:
>
> 1. DQT appears as **one row**, not two. The old `DQT (target v1.0)` row
>    existed because DQT had not yet been released; setting an aspirational
>    row beside competitors' shipped capabilities compared a plan to a
>    product. DQT is released now (1.17.0), so the single row is rated
>    against `src/dqt/` as it stands — and every bounded facet names what
>    is still missing.
> 2. The `Uses missingly` column stays **removed**. It was a facet only DQT
>    could score on, by construction — a self-certifying column that turned
>    a benchmarking tool into a marketing one. It is replaced by
>    **Extensibility**: can this tool consume analyses from an external
>    analyzer through a documented interface? That is the same underlying
>    property, stated so that others can actually compete on it.
>
> **Maintenance status is re-verified, not carried forward.** Baselinr sat
> at "Active (young)" here while its repository had been quiet since
> 2025-12-28; `dqt_competitors.md` §2.3 (re-verified 2026-12-13) records it
> **Dormant**. Benchmarking a roadmap against retired or ghost software
> produces a roadmap aimed at 2019.

Legend (per facet): `✓✓` strong · `✓` partial · `~` limited/niche · `-` none/out of scope

Facets:

- **Profiling** — SQL/data profiling (stats, patterns, keys, FKs)
- **DQ Diagn** — diagnostics across the six canonical dimensions
- **Rules** — declarative data-quality checks
- **Cleansing** — repair (standardization, dedup, lookup correction)
- **Metrics** — quantitative scores
- **Monitoring** — tracking data-quality metrics over time + alerts
- **Knowledge** — domain/reference data
- **Classif.** — semantic column typing
- **Missing (int)** — internal missingness/completeness stats
- **Impute (ext)** — advanced missingness/imputation, typically external
- **Reports** — scorecards, HTML/PDF
- **Viz/UI** — dashboards and interactive UI
- **Extensibility** — documented interface for plugging in external analyzers

---

## Status Key

| Status | Meaning |
|---|---|
| **Active** | Maintained and released as of December 2026 |
| **Dormant** | Public repository, no push for about a year; a design reference, not a live baseline |
| **Retired** | Project formally ended; archived or read-only |
| **Commercial** | Proprietary; open-source edition discontinued |
| **Research** | Academic prototype, not a maintained product |
| **Unverified** | Repository public but active maintenance not confirmed |

---

## Comparison

| Package | Status | Stack | Profiling | DQ Diagn | Rules | Cleansing | Metrics | Monitoring | Knowledge | Classif. | Missing (int) | Impute (ext) | Reports | Viz/UI | Extensibility |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **DQT (current)** | Active | Python / SQLite+PostgreSQL+SQL Server | ✓ | ✓✓ | ✓✓ | ✓✓ | ✓✓ | ✓ | ✓ | ✓ | ✓ | ✓ (bridge) | ✓✓ | ✓✓ | ✓ |
| **missingly** | Active | Python / DataFrame | ✓ | ~ | - | ~ | ✓✓ | ~ | - | - | ✓✓ | ✓✓ | ✓✓ | ✓ | - |
| **Great Expectations** | Active | Python / multi | ✓✓ | ✓✓ | ✓✓ | - | ✓✓ | ✓ | ~ | ~ | ✓ | - | ✓✓ | ✓ | ✓✓ |
| **Soda Core** | Active | Python / SQL | ✓ | ✓ | ✓✓ | ~ | ✓ | ✓ | - | - | ~ | - | ✓✓ | ~ | ✓ |
| **Baselinr** | Dormant (since 2025-12-28) | Python / SQL warehouse | ✓✓ | ✓✓ | ✓✓ | ~ | ✓✓ | ✓✓ | ~ | ~ | ✓ | ~ | ✓✓ | ✓ | ✓ |
| **SQL Server DQS** | Commercial | SQL Server | ✓✓ | ✓✓ | ✓✓ | ✓✓ | ✓ | ~ | ✓✓ | ~ | ✓ | ~ | ✓ | ✓ | ~ |
| **SSIS Data Profiling Task** | Commercial | SQL Server / SSIS | ✓✓ | ✓ | ~ | - | ~ | - | - | - | ✓ | - | ~ | ✓ | - |
| **Apache Griffin** | **Retired (2025)** | Java / Spark | ✓✓ | ✓✓ | ✓✓ | ~ | ✓✓ | ✓✓ | ~ | ~ | ✓ | ~ | ✓✓ | ✓ | ~ |
| **Talend DQ** | **Commercial (OSS retired 2024)** | Java / multi-source | ✓✓ | ✓✓ | ✓✓ | ✓✓ | ✓✓ | ✓✓ | ✓ | ✓✓ | ✓ | ~ | ✓✓ | ✓✓ | ~ |
| **MobyDQ** | Unverified | Python / pipelines | ✓ | ✓ | ✓ | ~ | ✓✓ | ✓✓ | ~ | ~ | ~ | ~ | ✓ | ~ | ~ |
| **OpenRefine** | Active | Java / tabular | ✓ | ~ | ~ | ✓✓ | ✓ | - | ✓ | ~ | ~ | ~ | ✓ | ✓✓ | ✓ |
| **DataLens (research)** | Research | Python / ML prototype | ✓✓ | ✓✓ | ~ | ✓✓ | ✓✓ | ✓ | ~ | ~ | ✓ | ✓✓ | ✓✓ | ✓✓ | ~ |
| **Redgate SQL Data Catalog** | Commercial | .NET | ~ | ~ | ~ | - | ~ | - | ✓✓ | ✓✓ | ~ | - | ✓✓ | ✓✓ | ~ |

---

## Ratings for `DQT (current)` — evidence

Each rating below is grounded in read source, not file size. A bounded facet
names what is still missing, because a rating without its boundary is
marketing:

| Facet | Rating | Evidence |
|---|---|---|
| Profiling | ✓ | `sql/profiling.py`: one aggregate query per table whatever the column count — `test_profiling_cost.py` counts the statements SQLite actually executes, because a per-column implementation returns identical numbers. Row/null/distinct counts; min/max/avg gated by the dialect; NULL co-occurrence patterns. **Bounded:** no format-pattern mining and no candidate-key/functional-dependency discovery yet (parity tasks `DQT-11`/`DQT-12`). |
| DQ Diagnostics | ✓✓ | `sql/diagnostics.py` emits all six canonical dimensions; `sql/referential.py` owns `referential_integrity` (orphan FK rows counted with anti-joins, composite keys matched whole). Validity and timeliness differ in kind and say so — neither invents a default. Held by `test_diagnostics.py`, `test_validity_and_timeliness.py`, `test_uniqueness_and_consistency.py`, `test_foreign_keys.py`. |
| Rules | ✓✓ | `sql/rules.py`: twenty-three expressions over a closed set — an unknown one is refused, not executed. Column-level (`NOT NULL`, `UNIQUE`, `RANGE`, `REGEX`, `REFERENCE`, `STRING_LENGTH`, `WHITESPACE`, `AGGREGATE_RANGE`, `MONOTONIC`) and table-level (`UNIQUE_TOGETHER`, `FOREIGN_KEY`, `CONDITIONAL_NOT_NULL`, `FRESHNESS`, `ROW_COUNT`, `SCHEMA_MATCH`, `DATE_GAP`, `COLUMN_ORDER`, `TEMPORAL_WINDOW`, `PARENT_COVERAGE`, `SCHEMA_SPEC`, `KEY_DIFF`) plus cross-table reconciliation (`ROW_COUNT_MATCH`, `AGGREGATE_MATCH`). Compiled to grouped aggregate SQL, one scan per table (`test_rules_cost.py`); identifiers quoted through the live dialect and literals bound (`test_sql_injection.py`); `REGEX` refused on SQL Server by name rather than reporting a false result. |
| Cleansing | ✓✓ | `sql/cleansing.py`: `cleanse_plan` / `cleanse_apply` / `revert` with a persisted log, an apply-time fingerprint check and a revert-time staleness check (NEW-N); quarantine moves violating rows reversibly with their reason; deduplicate streams at scale. `run()` cannot reach any of it — `test_architecture.py::TestProfilingCannotMutate` and `tools/arch_audit.py` enforce that. Held by `test_cleansing.py`, `test_quarantine_plan_apply.py`, `test_revert_stale_check.py`, `test_deduplicate_plan_apply.py`, `tests/integration/test_cleansing_roundtrip.py`. |
| Metrics | ✓✓ | `sql/metrics.py` scores per column, per table and per run, stored as `DQMetric` rows in `RunStore` so they can be trended (`/ui/trends`); the run score is the mean over columns, not the mean of table means — `test_metric_rollups.py` holds that choice. |
| Monitoring | ✓ | `sql/monitoring.py` compares every metric against the stored previous run and reports falls only, past a configured tolerance (`test_drift_detection.py`); `metric_thresholds` raises score-floor issues (1.17.0, `test_threshold_issues.py`); outbound webhook alerts with a trigger ladder, URL masking, and durable cross-run cooldown suppression + per-dimension grouping via `alert_state` (parity DQT-13, 2026-12-30; `test_alerts.py`); `compare_runs` diffs two stored runs bilingually (`test_run_comparison.py`); the `sql/anomaly.py` statistical engine (parity DQT-14, 2026-12-30) judges each metric against its last `window_size` runs — z-score / MAD / EWMA / relative-rate / same-weekday bands, stdlib-only, silent below `min_history_runs` — with the trends chart drawing each series' spread as a band (`test_anomaly_detection.py`); `/ui/fleet` and `/health` for the loop. |
| Knowledge | ✓ | `sql/knowledge.py` behind the `REFERENCE` expression: values must appear in a reference list or table, matched with an anti-join over `SELECT DISTINCT` so duplicate reference rows cannot inflate the denominator; optional Persian character folding (`test_knowledge.py`). |
| Classification | ✓ | `classification.py` + `sql/semantic_typing.py`: locale-aware semantic validators — email, IBAN, SHEBA, Iranian national id, Iranian mobile/landline, Shamsi date — plus column-name hints and Persian normalization, as a pipeline stage populating `ColumnResult.semantic_type`. **Off by default:** the only stage that reads real values into Python (`test_classification.py`, `test_classification_runs.py`, `test_semantic_validator.py`). |
| Missing (internal) | ✓ | Null counts and ratios in the profiling pass, plus co-occurrence patterns — which columns are NULL in the same rows — as one bounded `GROUP BY` per table, off by default (`sql/missingness.py`, `test_missingness_patterns.py`). DQT counts and reports the pattern; it asserts nothing about why. |
| Impute (external) | ✓ | `bridges/missingly.py`: hands a **bounded sample** to `missingly`, which infers the missingness mechanism over a DataFrame; DQT renders the analysis into the EN/FA reports through `external_analyses`. It does **not** write imputations back to SQL — the bridge analyses, the database stays the source of truth. Optional extra; DQT is fully usable without it (`tests/unit/bridges/`). |
| Reports | ✓✓ | `sql/reports.py`: self-contained HTML (verified zero external references) plus a printable PDF behind the `pdf` extra with the packaged Persian-capable font; bilingual EN/FA with RTL in both, one shared row builder so a statistic cannot appear in one and not the other (`test_report_contract.py`, `test_pdf_report.py`, `test_report_language.py`, `test_report_charts.py`). |
| Viz/UI | ✓✓ | `ui/`: a read-only FastAPI dashboard over `RunStore` — seven JSON routes (five data, two liveness) and thirteen server-rendered HTML screens, no JS and no build step. Loopback-only by default; `DQT_UI_TOKEN` turns on an opt-in token gate (`tests/unit/ui/`). |
| Extensibility | ✓ | `bridges/base.py` defines the bridge interface and `bridges/missingly.py` is the shipped implementation; `tools/arch_audit.py` keeps bridge imports out of core. The parity campaign adds a `veridist` bridge (task `DQT-15`) through the same interface. |

**Honest summary:** measured against the feature floor in
`dqt_competitors.md` §1, DQT meets **15 of 15** requirements — counted
2026-09-06 at 1.1.0 and re-read against the 1.17.0 tree for this revision;
nothing in the floor regressed. What the floor does not measure is
**breadth of analysis**: the parity roadmap (`PARITY_ROADMAP_FA.md`, kept in
the private `engineering-docs` space) scores every technical dimension
against the strongest competitor, and the fifteen tasks `DQT-01`…`DQT-15`
are the plan that closes the gaps it names. `dqt_competitors.md` §1 remains
the itemized version and is authoritative where the two differ.

---

## Notes on specific entries

- **Apache Griffin** was retired in September 2025 and moved to the Apache Attic
  in November 2025; all its resources are read-only. Keep it as a *design
  reference* for its rule-DSL-plus-metrics model, not as a live competitor.
- **Talend**: the open-source Talend Studio was retired on 31 January 2024;
  Talend is now part of Qlik and the data-quality capability is commercial. Its
  column-level quality bars remain the best UX reference in this table, but it is
  no longer an OSS baseline anyone can adopt.
- **DataLens** in this table means the **research prototype**
  (arXiv:2501.17074) — an ML-oriented tabular data-quality dashboard. It is
  *not* Yandex DataLens, the commercial BI product of the same name. Earlier
  revisions of the UI documents blended the two, attributing BI dashboard
  features (widgets, cross-filtering, selectors, parameters) to the research
  tool. See `DQT-UI-Ecosystem.md`.
- **MobyDQ**: repository public and not archived, but active maintenance is
  unconfirmed. Marked Unverified rather than assumed alive.
- **Baselinr** was the closest direct competitor to DQT's stated positioning:
  open-source data quality and observability for SQL warehouses, with
  profiling, drift and anomaly detection, rules, a dashboard, CLI and Python
  SDK. It has been **dormant since 2025-12-28** (`dqt_competitors.md` §2.3,
  re-verified 2026-12-13 — no push in about a year). Read its feature menu
  as a design reference and its trajectory as the section's warning: feature
  breadth without maintenance dies. The "closest competitor" title is
  historical.

---

## Maintenance rule

Re-verify every `Status` cell before using this matrix to justify a roadmap
decision. Two of the original eight competitors were retired between the matrix
being written and being re-read. A matrix that is not re-verified is a matrix
that quietly benchmarks against ghosts.
