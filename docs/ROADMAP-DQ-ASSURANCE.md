# DQT Roadmap — From a Detection Tool to a Data-Assurance System

> **Status:** planning document. Every "current state" claim below was verified
> against the code on this working copy (2026-12-27); the "opportunities" are
> gaps observed during that review, not certified absences. Nothing here is a
> `[x] DONE` claim — per `docs/HONESTY-GATE.md`, a feature counts only once a
> named passing test exercises it.

## Why this roadmap exists

DQT today is a strong **detection** toolkit: it can profile, rule, diagnose,
and report on a database. But a DBA does not live in a detection tool. A DBA
lives in an **assurance** system — something that runs continuously, notices
when quality drifts, tells the right person, spans the whole fleet, and tracks
the fix through to verification.

This roadmap charts that evolution: from *"run it and read the report"* to
*"it watches, alerts, and helps me act."*

## Guiding principles (non-negotiable)

These come from `AGENTS.md` and bind every phase below:

- **TDD, always.** Failing test first; no implementation lands untested.
- **Gates before "done".** `ruff check` + `ruff format --check` +
  `mypy --strict` + `pytest --cov=src/dqt` (floor 95, never overridden on the
  CLI) + `tools/arch_audit.py` + `tools/doc_audit.py`.
- **`sonarqube-compliance` skill.** Zero new issues on the diff; 100% line +
  branch coverage on new/changed code; no `# noqa`/exclusions/skips to get
  green. (See that skill's *Integration & rescan gotchas* section — complexity
  rules are verified by re-scan, refactors move issue keys, PR comments can
  block a merge.)
- **Unicode / Persian is a first-class target.** Real Persian fixtures
  (RTL, ZWNJ, ی/ک, combined digits, NFC/NFD) on every text path.
- **Scope discipline.** No service/performance monitoring, no masking /
  compliance / MDM, no pandas-first path, no drive-by dependencies.
- **Architecture rules.** Dependencies point inward; drivers live only in
  `sql/dialects/`; no dialect-name branching outside the dialect layer;
  `viz.py` does no I/O; **`run()` can never cleanse**.
- **Performance rules.** Set-based SQL, single-pass profiling, grouped rules,
  bounded evidence (`LIMIT`), connection reuse, chunked reads.

## Current state (verified against the code)

What already exists, and what each phase builds on:

| Area | What is there today |
|---|---|
| Detection facets | profiling, rules (compiled to set-based SQL), diagnostics, dedup, metrics, semantic typing, `suggest`, quarantine, reconciliation, date-gap, conditional-not-null, foreign-key |
| History / storage | `RunStore` persists runs, metrics, issues, rule results; `get_score_changes`, `get_rule_history`, `get_dimension_scores` already exist |
| Web UI | a **minimal, read-only FastAPI skeleton** (`src/dqt/ui/app.py`): overview / run / columns / issues / rules / rule-history screens + a JSON API. **No authentication**, loopback-only by design |
| Visualization | `viz.py` returns chart objects, performs no I/O |
| Pipeline config | `DQPipelineConfig` has `include_schemas` / `exclude_schemas` / `include_tables` / `exclude_tables` (**exact names only**), applied by the pipeline, with include/exclude overlap validation |
| Dialects | SQLite, PostgreSQL, SQL Server |

**Opportunities observed (the motivation for the phases below):** no
scheduling or alerting; no fleet-wide view; trend analysis limited to
score/rule history (no drift detection); no issue lifecycle or ownership; no
rule governance/versioning; no CI data-contract gate; no freshness/SLA rules;
cross-table DQ is limited; no cost estimation or incremental scanning; no
external integrations; the UI is a skeleton without auth.

## Phased roadmap

### Phase 1 — Visibility & control *(highest leverage)*

Turn "something that gets measured" into "something that gets **seen and acted
on**."

- **Real dashboard** (grow the skeleton): authentication, a **fleet view**
  (switch between connections), **trend charts** (from `score_changes` +
  `viz.py`), drill-down from a metric to the offending rows.
- **Scheduling + alerting:** scheduled rule-set runs; notify on threshold
  breach (webhook / email / Slack).
- **Exclusion UX:** glob/regex patterns over `exclude_tables` /
  `include_tables`; a UI toggle; named include/exclude profiles.

Builds on: the `ui/app.py` skeleton, `RunStore`, `score_changes`, `viz.py`,
`DQPipelineConfig.exclude_*`.

### Phase 2 — Governance & workflow

- **Rule governance:** versioning, a shared library/templates, per-environment
  profiles (dev / staging / prod).
- **Issue lifecycle:** triage → assign → track → verify, with **ownership**
  so an issue routes to the person who owns the table.
- **Data contracts + CI gate:** schema + DQ expressed as versioned code; gate
  the pipeline so bad data is *prevented*, not just reported.

### Phase 3 — DQ intelligence depth

- **Freshness / SLA** (temporal) rules; **cross-table / relational** DQ.
- **Auto rule-recommendation** (extend `semantic_typing` + `suggest`);
  **anomaly detection** beyond fixed rules.
- **Rule simulation / dry-run**; **explainability** ("why did this fail" —
  extend `knowledge.py`).

### Phase 4 — Production scale & ecosystem

- **Incremental + cost-estimated** scanning (only changed data; "what will this
  scan cost?").
- **Webhooks / integrations** (data catalog, ticketing); **export**
  (PDF / HTML / CSV).
- **Safe auto-remediation** with rollback — deliberate, and never violating
  `run() ≠ cleanse`.

## Phase 1 — delivery detail

| Deliverable | What it does | Existing substrate |
|---|---|---|
| Exclusion patterns | glob/regex over `exclude_tables` / `exclude_schemas` | `DQPipelineConfig` + the pipeline's include/exclude filter |
| Dashboard auth | gate the UI so it is not an unauthenticated schema map | `ui/app.py` (currently no-auth, loopback) |
| Fleet view | aggregated health across connections | `RunStore` (`connection_id`) |
| Trend charts | score/rule over runs, as charts | `get_score_changes` + `viz.py` |
| Alerter | threshold + notify-on-breach | `RunStore` + metrics |

**Approach:** TDD; the full gate set above; no suppression; Persian fixtures on
every text path. **First concrete piece:** *exclusion patterns* — small, builds
on existing config, low risk, immediate value.

## Non-goals (scope discipline — do not drift)

- Service / performance monitoring; masking / compliance / MDM.
- A pandas / DataFrame-first analysis path.
- New third-party dependencies "just in case" (optional deps stay behind an
  extra).
- `run()` must never reach a mutating cleansing call.
- `azure-pipelines/` never goes to the public GitHub remote.

## Risks & dependencies

- **GitHub source-of-truth is currently unreachable** — pushing/merging this
  branch (and the pending Sonar remediation) is blocked until it returns.
- **Dashboard auth is a safety issue, not a nicety** — `ui/app.py`'s own
  docstring warns that an unauthenticated UI publishes a production schema map.
- **Fleet/scale work depends on `RunStore` connection modeling.**
- **Every phase must keep the suite green and coverage ≥ 95** — a red suite is
  never merged.

## Cross-references

- `AGENTS.md` — gates, scope, TDD, honesty gate, delivery workflow.
- `sonarqube-compliance` skill — rule tables + *Integration & rescan gotchas*.
- `docs/00-START-HERE.md` — documentation index.
- `docs/CONVENTIONS-DQT.md` — facet model and conventions.