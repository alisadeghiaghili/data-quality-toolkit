# data-quality-toolkit (`dqt`)

[![License: BUSL-1.1](https://img.shields.io/badge/license-BUSL--1.1-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.14-blue.svg)](pyproject.toml)
[![Coverage gate](https://img.shields.io/badge/coverage%20gate-95%25-brightgreen.svg)](pyproject.toml)

## Status: stable

Version `1.18.0`. The `1.x` line means the public API will not break without
a major version. Four surfaces are frozen and each is held by a test: the
export list, the CLI's flags and exit codes, the config file's keys and
defaults, and the six JSON endpoints. The HTML screens are deliberately
outside the freeze — their URLs are stable, their markup is not.

See [`CHANGELOG.md`](CHANGELOG.md) for the five gates behind the number, and
[`docs/API-STABILITY.md`](docs/API-STABILITY.md) for what the promise covers
and how anything leaves it.

What that bar meant, in the plan's own words, was closing everything that was
either **silently wrong** or **false in a shipped docstring**. Both are now
closed: `regex` rules evaluate on SQLite, the CLI forwards the rule files it
is given, `run()` reports failure instead of returning success on it,
`dimension` no longer carries two meanings, cleansing is genuinely reversible,
and the exit code is a contract rather than a constant.

**What is still true and worth knowing before you point this at anything.**
Profiling opens the connection read-only and cannot be made to write —
`run()`'s call graph contains no path that mutates. Cleansing does write, and
is reached only by calling it deliberately: `cleanse_plan()` computes and
stores a change set without touching anything, `cleanse_apply(plan_id)`
executes that stored plan, and `revert(plan_id)` undoes it. The fourth
operation, **quarantine**, moves rule-invalid rows to a destination table you
own instead of deleting them — with their reason, reversibly, and with no DDL
from DQT (it generates the destination; you create it). The legacy
`apply_cleansing()` remains reversible only by hand, and only while you still
hold the log it returns — prefer the triple.

Supported and exercised against a live server in CI: **SQLite**,
**PostgreSQL** and **SQL Server**.

One difference matters more than the others. `read_only` means different
things per database, and DQT reports which you are getting rather than
implying they are the same:

| Database | `read_only=True` gives you | Who refuses a write |
|---|---|---|
| SQLite | `mode=ro` on the connection | the driver |
| PostgreSQL | a read-only session | the server |
| SQL Server | an ODBC access-mode hint | **nobody** |

On SQL Server the hint is advisory — but DQT no longer warns you blindly.
Opening a `read_only=True` connection **probes the login's real permissions**
(`fn_my_permissions`): a verified read-only login opens **silently**, because
silence is what a guarantee should sound like; a login that can write gets a
`RuntimeWarning` **naming the permissions it holds**; and a probe that cannot
run falls back to the plain advisory warning. DQT still refuses to build a
mutating statement itself, but a write that reaches the server will land.
**Connect with a read-only login there** — the recipe is in
`examples/mssql_read_only_login.sql`, and a live-server test asserts both
directions, so the limitation cannot quietly stop being true without someone
noticing.

Full audit: `DQT-critical-review.md`.

---

A SQL-first, DBA-oriented data-quality toolkit. Point it at a database, get back
profiling statistics, rule violations, quality metrics, and an HTML report — all
computed with SQL, against the live database, without extracting the data.

## What it does

- **Schema discovery** — enumerate schemas, tables, and columns.
- **Diagnostics** — all six quality dimensions. Completeness, uniqueness,
  consistency and referential integrity are answerable from the data alone.
  **Validity and timeliness are not**, and DQT says so rather than guessing:
  validity is measured when classification supplies an expectation, and data
  age is reported as a measurement always but only called *stale* against a
  maximum you configure. Whether ninety days is stale depends on whether the
  table is a ledger or an archive, and nothing in the data says which.
- **Referential integrity** — foreign keys are discovered and orphan rows
  counted with an anti-join: one `COUNT(*)` per key, no rows materialised.
  Composite keys are matched whole, and a NULL reference is not an orphan.
- **Missingness patterns** — optionally, which columns are NULL in the *same
  rows*. Three columns each 20% NULL might be one broken feed dropping all
  three together, or three unrelated gaps; the null counts cannot tell you
  which. One bounded `GROUP BY` per table, off by default.
- **Classification** — optional semantic typing: email, IBAN/Sheba, Iranian
  national ID, mobile and landline numbers, Shamsi dates. **Off by default**,
  because it is the only stage that reads real values rather than aggregating
  — and the validators are most useful exactly where the values are most
  sensitive. One bounded query per table when enabled.
- **Profiling** — row counts, and per column: null count, minimum, maximum,
  mean and distinct count, with completeness scored from them. All of it in
  **one aggregate query per table**, whatever the column count. `MIN`/`MAX`/
  `AVG` are asked for only where the column's type supports them, so a text
  column reports no mean rather than a misleading zero. The same single pass
  also computes type-gated counters — zeros, negatives and a standard
  deviation for numeric columns, empty-string counts and length bounds for
  text — and `extract_patterns` (opt-in) mines each text column's sampled
  values into character-class format masks that keep Persian digits (`۹`)
  distinct from ASCII (`9`).
- **Diagnostics** — turn statistics into structured, evidence-carrying issues.
  All six dimensions.
- **Rules** — declarative checks from YAML or JSON: twenty-three expressions over
  a closed set (nine column-scoped, the rest table-scoped — composite keys,
  undeclared foreign keys, conditional requirements, cross-table
  reconciliation, freshness, volume ranges, schema shape, date coverage,
  string length, whitespace hygiene, aggregate bounds, monotonicity,
  intra-row column order, temporal windows, parent coverage, schema spec,
  key-based table diff), with optional
  threshold ladders (warn before fail, plus an optional critical tier),
  row filters, per-group segmentation (`group_by`), sample failing rows,
  and per-rule enable/disable.
- **Alerts** — outbound webhook actions on a completed run, with a trigger
  ladder (`all` / `on_failure` / `on_critical_failure` / `warning`), a
  bounded payload, and the URL masked as a credential would be. A scheduled
  job's repeated identical failures are suppressed inside a durable
  `cooldown_seconds` window (optionally grouped per DQ dimension with
  `group_by_dimension`); failed deliveries are retried, never suppressed.
- **Candidate rules** — `dqt suggest-rules` reads what a profile measured
  (or, with `--from-store`, what the most recent run stored) and proposes
  the rules that would keep it measured: a file for a human to review,
  never applied, in JSON or YAML.
- **Candidate key discovery** — opt-in
  (`ProfilingConfig.discover_dependencies`, or
  `suggest-rules --discover-dependencies`) clean-room SQL discovery of
  unique column combinations and `X -> Y` functional dependencies (g1
  violation counts), fed into the suggestions as `UNIQUE_TOGETHER`
  candidates for discovered composite keys.
- **Contract conversion** — `dqt.contracts` converts Open Data Contract
  Standard (v3) documents to DQT rules and back, for the seven checks the
  expressions can carry; an unsupported check — or a rule the check shapes
  cannot express — is refused loudly by name rather than silently dropped.
- **Metrics and storage** — per-run metrics and issues persisted to a local
  SQLite store, scored per column, per table and per run.
- **Monitoring** — every metric records how far it moved since the previous
  run. A **fall** past a configured tolerance is reported; an improvement never
  is, and a metric seen for the first time has no drift rather than zero drift.
  Two stored runs can also be diffed end to end — `compare_runs`, surfaced as
  `dqt diff-runs` — schema changes, row-count and column-stat deltas, and
  issues appeared versus resolved, as a bilingual EN/FA HTML page. A
  statistical **anomaly engine** (parity DQT-14) judges each metric against
  the distribution of its last `window_size` stored runs — z-score, MAD, EWMA,
  relative-rate, or same-weekday seasonal bands, stdlib-only — and stays
  silent below `min_history_runs` rather than inventing a verdict; the trends
  chart draws each series' own spread as a band.
- **Reporting** — a self-contained HTML report, **bilingual EN/FA**
  (`--language fa` renders it right-to-left), with score bars, severity
  badges, per-rule verdicts and sample failing rows, a machine-readable JSON
  export (`--json-out`) for CI and dashboards, and optionally a printable
  **PDF** (`pip install "dqt[pdf]"`, then `dqt profile --pdf`). Persian
  renders correctly in both. The PDF is behind an extra because every PDF
  library is heavy and a lean install is worth more.
- **Read-only HTTP API and dashboard** — an optional FastAPI surface over the
  stored results, with server-rendered screens: overview, run, **columns**
  (every statistic profiling computed), issues, rules with a pass-rate
  trend, score **trends**, the connection **fleet** view, and a
  self-refreshing **wallboard**. `/health/ready` publishes a compact JSON
  health report — run-store readability, pipeline freshness, score floor —
  for external uptime monitors. The run screen leads with what got worse
  since the previous run.

Supported databases: **SQLite**, **PostgreSQL** and **SQL Server**, all three
exercised against a live server in CI. MySQL is not supported.

SQL Server needs a system ODBC driver that pip cannot install, so
`pip install "dqt[sqlserver]"` is necessary but not sufficient — install
Microsoft's `msodbcsql18` as well. The dialect imports `pyodbc` lazily and
names the extra when it is missing. For `regex`, DQT probes the server
instead of checking its version: a server whose `REGEXP_LIKE` answers the
semantic probe matches natively; one without it (measured: SQL Server 2019
and 2022 — error 195) gets a named refusal rather than zero violations.

Adding a database means registering a dialect in `dqt.sql.dialects`, not
editing branches across the codebase: identifier quoting, the read-only
incantation, regex matching and introspection are all asked of the dialect
rather than decided by the caller. Connections use DB-API 2.0 drivers
directly; SQLAlchemy is not a dependency.

## What it deliberately does not do

Service or performance monitoring (latency, CPU, wait stats), data masking,
compliance tooling, MDM / golden-record, and pandas DataFrame analysis. These are
permanent non-goals, not gaps.

## Install

**New here, or standing this up against a real database?** Read
[`docs/GETTING-STARTED.md`](docs/GETTING-STARTED.md) — it covers the
read-only login, the SQL Server ODBC driver and its certificate default,
rules, the dashboard, and scheduling.

```bash
pip install -e .                 # core
pip install -e ".[postgres]"     # + PostgreSQL driver
pip install -e ".[ui]"           # + FastAPI read-only API
pip install -e ".[bridges]"      # + optional sibling analysers (missingly, veridist)
pip install -e ".[dev]"          # + test and lint tooling
```

Requires Python 3.11 or newer.

## Run

```bash
dqt profile --dsn "sqlite:///path/to/database.db"   # profile, rules, report
dqt fleet   --config fleet.yaml                     # many databases, concurrently, one store
dqt check   --dsn "..." --rules rules.yaml          # rules only, for CI
dqt serve   --store dqt_runs.db                     # the read-only dashboard
dqt suggest-rules --dsn "..." --output rules.json   # candidate rules to review
dqt suggest-rules --from-store --output rules.yaml  # same, from a run store
dqt diff-runs --base RUN_A --target RUN_B           # what changed between two runs
dqt mcp --store dqt_runs.db                         # the read-only MCP server (stdio)
```

`suggest-rules` reads what a profile measured — or, with `--from-store`,
the most recent run's stored statistics, which cannot carry enum suggestions
because the store holds measurements, not values — and proposes the rules
that would keep it measured. The review file is JSON or YAML (`--format`, or
inferred from a `.yaml`/`.yml` output path); nothing is applied. With
`--discover-dependencies` it also proposes `UNIQUE_TOGETHER` candidates for
composite keys found by dependency discovery (live profiling mode only).

`dqt profile --bridge-missingly` and `--bridge-veridist TABLE.COLUMN` fold a
sibling analyser's findings into the same report — missingness analysis per
table, and a distribution fit per column — without writing any Python. They
are opt-in and need `pip install "dqt[bridges]"`; a missing sibling or a bad
column spec is reported and skipped, never failing the run.

`dqt mcp` runs a **read-only** Model Context Protocol server (JSON-RPC 2.0
over stdio) over a run store, so an AI agent or dashboard can list runs, read
summaries, issues, fleet health, and suggested rules. It is read-only by
import graph: the server module cannot reach the cleansing path, so what it
exposes is DQT's results and nothing else.

`dqt diff-runs` compares two stored runs and prints a text summary, or with
`--output` writes a bilingual HTML diff (`--language fa` renders it
right-to-left). It is an inspection command, not a gate: it exits 0 whenever
the comparison worked, and 3 only when a named run is not in the store.

`dqt serve` binds `127.0.0.1` and **refuses** any address other machines can
reach, unless told that something authenticates in front of it. The dashboard
has no login, and what it serves is a map of your schema.

From Python:

```python
from dqt import from_dsn

pipeline = from_dsn("sqlite:///path/to/database.db")
result, report_path = pipeline.run()

print(f"{result.status}: {len(result.issues)} issue(s)")
print(f"report: {report_path}")
```

Count issues from `result.issues` only. The per-schema, per-table and per-column
lists are overlapping views of the same issues — summing them double-counts. See
`docs/CONVENTIONS-DQT-data-model.md` §1.

`result.status` is `"failed"` when a stage could not run at all, `"partial"`
when a stage ran but skipped part of its input, and `"success"` only when
neither happened. Reporting a degraded run as a success is what `NEW-B`
exists to stop, so check the status rather than assuming a returned result
means a clean one; `result.stage_errors` says what went wrong.

## Cleansing on a large table

Cleansing is the one part of DQT that genuinely reads rows: it records a
before-value for every change so `revert()` can put it back. Everything else
aggregates inside the database.

Those reads are **paged by the row's primary key**, not taken all at once, so
the planner's memory is bounded by the page size rather than by the table.
Each page's query finishes before that page's writes are issued, and the next
page resumes after the last key seen — an `UPDATE` to some other column does
not move a primary key, so no row is skipped or read twice.

This is why cleansing refuses a table with no primary key on a dialect
without a stable row locator. The refusal names the fix: give the table a key.

## Rules

Rules are declarative, defined in YAML or JSON, and compile to set-based SQL —
never a row-by-row loop. **Twenty-three expressions**, over a closed set: nine
column-scoped (`NOT NULL`, `UNIQUE`, `RANGE`, `REGEX`, `REFERENCE`,
`STRING_LENGTH`, `WHITESPACE`, `AGGREGATE_RANGE`, `MONOTONIC`) and the rest
**table-scoped**, compiled once per table. The table-scoped family:
`UNIQUE_TOGETHER` (a composite key the schema does not declare),
`FOREIGN_KEY` (referential integrity for relationships the database does
*not* enforce, which is where orphans accumulate), `CONDITIONAL_NOT_NULL`
("when `status` is `shipped`, `shipped_at` must be set"), the reconciliation
pair `ROW_COUNT_MATCH` / `AGGREGATE_MATCH` (this table against a reference
table, with an explicit tolerance — and, added 2026-12-30, per-side
`source_filter`/`reference_filter`, `group_by` segmentation, and a
`reference_connection` naming a second read-only database, so two stores on
two engines can be reconciled with the comparison done in `Decimal`), and
the monitoring trio `FRESHNESS` (is
data still arriving?), `ROW_COUNT` (did the load land a plausible number?)
and `SCHEMA_MATCH` (did the migration keep the shape?), plus `DATE_GAP`
(are business days missing between the first and last date a column holds?
— the coverage walk, added 2026-12-15), `COLUMN_ORDER` (do two columns of
one row satisfy `start_date <= end_date`? NULLs are not violations, added
2026-12-30), `TEMPORAL_WINDOW` / `PARENT_COVERAGE` (a child's event inside
a parent's window — a NULL upper bound is an open interval — and every
parent row having at least `min_children` child rows, added 2026-12-30),
`SCHEMA_SPEC` (does the table match its declared column spec? Zero
queries, added 2026-12-30), and `KEY_DIFF` (do two tables agree key by key?
counts missing / extra / mismatched keys with a duplicate-key guard, added
2026-12-30). Unknown expressions are rejected
rather than executed — the closed set is what keeps a rule file from
becoming an arbitrary-SQL escape hatch.

Count-based rules carry optional rule-level knobs: a two-tier `thresholds`
ladder (`warn` before `fail`, counts or percents), a `filter` row subset,
`sample_rows` (up to five failing rows in the evidence), and `enabled`.
A `NOT NULL` rule also takes `params.sentinels` — up to 64 coded-missing
values (uniform strings, or uniform finite numbers) counted as violations
through the same predicate the sample and the quarantine move use.
`docs/GETTING-STARTED.md` §5 covers each with its YAML.

A rule file can be individually sound and together wrong, and `dqt check`
says so by name before it runs: `validate_rules` (importable as
`from dqt import validate_rules`) detects **duplicate rule names** (the run
summary and issue attribution key on the name, so two rules sharing one
would merge their verdicts), **duplicate checks** (same expression, scope
and parameters — a second verdict for the same evidence), and **conflicting
ranges** (two ranges over one column whose intersection is empty, so every
row fails at least one). The findings are advisory: named on stderr, the run
proceeds, and the exit code stays the data's verdict.

No rule takes SQL from you: identifiers are quoted and checked against the
table, values are bound parameters.

**Rules on the same table share one scan.** Each check compiles to aggregate
expressions rather than to a statement, and the checks over a table are run as
a single `SELECT`. Twenty rules on your busiest table cost one pass, not
twenty. The exceptions pay their own scan, and say so: a `REFERENCE` rule
pointing at a reference *table* (a join changes which rows the other
aggregates would see), the reconciliation pair (one-row derived tables — the
shape that answers even on empty tables), and filtered rules (a WHERE that
narrows rows is never shareable with an unfiltered check; two rules sharing
one filter share its scan). `SCHEMA_MATCH` pays none — it compares the
discovered column metadata, and no query runs for it at all.

If the database rejects a batched statement, DQT retries its checks one at a
time — so a mistake in one rule costs you that rule's verdict, not the whole
table's report.

### `REFERENCE` — values must come from a known set

The validity check neither `REGEX` nor `RANGE` can express: membership of a
set that lives in the data rather than in a pattern.

```yaml
- name: city-is-known
  dimension: validity
  severity: error
  expression: REFERENCE
  scope: { table_pattern: customers, column_pattern: city }
  params:
    reference_table: ref_cities
    reference_column: name
    normalize_persian: true      # optional; off by default
```

A reference **table** compiles to an anti-join, so matching a large table
against its reference is the query planner's work rather than Python's. For a
vocabulary small enough to read in the rule file, use `params: {values: [...]}`
instead — those are bound as parameters, never interpolated.

`normalize_persian` folds Persian and Arabic letter and digit variants on
**both** sides before comparing, in SQL. `شيراز` written with an Arabic yeh is
the same city as `شیراز` with a Persian one, and a check that calls them
different values reports a problem that does not exist. It is off unless
asked: changing values silently is not a data-quality tool's job.

**DQT ships no reference data.** A tool that carries its own country list is
one stale release away from reporting correct data as invalid, and a false
positive on a clean table costs more trust than the convenience is worth. DQT
provides the mechanism; you provide the authority.

`UNIQUE` counts duplicates with `COUNT(DISTINCT ...)`, which has to hold every
distinct value it sees. On a high-cardinality column of a very large table
that is the one operation in DQT that can cost real memory on the server, so a
rule may opt into an estimate:

```yaml
- name: unique-customer-email
  dimension: uniqueness
  severity: error
  expression: UNIQUE
  scope: { table_pattern: customers, column_pattern: email }
  params: { approximate: true }
```

Whether an estimate is acceptable is a property of the check, not of the run,
which is why it is set per rule. Only SQL Server has a native estimating form
(`APPROX_COUNT_DISTINCT`); SQLite has none and PostgreSQL's is an extension
rather than core, so on those the rule answers exactly. **Either way the
issue's evidence carries `approximate`**, so a reader never has to guess which
kind of number they are looking at — an estimate and an exact count are
different claims.

## Sampling

Profiling can read a sample instead of the whole table:

```yaml
sampling:
  strategy: first_n   # or: random
  limit: 50000
```

**Rules never sample, and that is deliberate.** A profile is a *description* —
"about 12% of `email` is NULL" is useful whether it came from every row or
from fifty thousand, and the profile records which. A rule is a *verdict*, and
"`email` has no duplicates" read off a sample means "none among the rows I
looked at", which is a far more reassuring claim than the evidence supports.

Every sampled profile carries the strategy and limit it was taken with, so a
reader never has to guess which kind of number they are looking at.

`seed` is **refused** for a random sample rather than quietly ignored: none of
the three engines can seed one inside a single subquery. With `first_n` it is
accepted and harmless, because that sample is already reproducible.

## Exit codes

`dqt profile` is meant to be usable as a data-quality gate in CI, which means
the exit code is a contract:

| Code | Meaning |
|---|---|
| `0` | Nothing at or above the chosen threshold was found. |
| `1` | At least one `error` or `critical` finding. |
| `2` | `warning` findings only, with `--fail-on warning`. |
| `3` | Configuration or connection error — DQT never reached your database. |
| `4` | Internal error — DQT reached your database and then broke. |

`--fail-on {error,warning,none}` chooses the threshold at which findings
become a failure; the default is `error`, so warnings are reported but do not
fail a build.

Two properties worth relying on. A run that did not finish outranks whatever
it managed to find, so a broken run never reports `1` — `3` and `4` mean the
verdict on your data is unknown, not clean. And `--fail-on` governs findings
only: `--fail-on none` still exits `3` on a connection failure, because
choosing not to gate on data quality is not the same as choosing not to be
told the run failed.

The `3`/`4` split tells you where to look: `3` is your invocation, `4` is a
bug in DQT.

```bash
dqt profile --dsn "sqlite:///app.db" --rules rules.yaml --fail-on error
echo "exit=$?"
```

## Documentation

| Document | What it covers |
|---|---|
| [`docs/00-START-HERE.md`](docs/00-START-HERE.md) | Entry point: source-of-truth hierarchy and verified state of the code. |
| [`docs/GETTING-STARTED.md`](docs/GETTING-STARTED.md) | The tour: connections, rules (every expression and knob), the dashboard, cleansing and quarantine, alerts, CI gating. |
| [`docs/SCHEDULING.md`](docs/SCHEDULING.md) | Handing DQT to cron / Task Scheduler / systemd: the recipes, the change gate, and reading what comes back. |
| [`docs/CONVENTIONS-DQT.md`](docs/CONVENTIONS-DQT.md) | Scope, vocabulary, safety model, supported dialects. |
| [`docs/CONVENTIONS-DQT-data-model.md`](docs/CONVENTIONS-DQT-data-model.md) | Classes, aggregation contract, storage schema. |
| [`docs/API-STABILITY.md`](docs/API-STABILITY.md) | What the public API promises, and how a name leaves it. |
| [`docs/BACKLOG.md`](docs/BACKLOG.md) | Defects with no task ID yet, and open design questions. |
| [`AGENTS.md`](AGENTS.md) | Enforceable working rules for contributors. |
| [`DQT-critical-review.md`](DQT-critical-review.md) | The 2026-08-11 execution-based audit. |

## Development

All gates must pass before a change is considered done:

```bash
ruff check src/ tests/
ruff format --check src/ tests/
mypy src/dqt/ --strict
pytest --cov=src/dqt
pytest --collect-only -q | tail -1     # count must not decrease
```

The coverage floor lives in [`pyproject.toml`](pyproject.toml)
(`fail_under = 95`) and is deliberately **not** passed on the command line: a
flag overrides the config silently, which is the two-number failure
`tests/unit/test_coverage_gate.py` exists to prevent.

Docstrings are Google style, English only, and may only describe behaviour a
passing test covers.

## License

Source-available under the Business Source License 1.1 (BUSL-1.1), not an
OSI-approved open-source license — see [LICENSE](LICENSE) and
[NOTICE.md](NOTICE.md). On 2030-09-04 the license converts automatically to
the Apache License, Version 2.0.
